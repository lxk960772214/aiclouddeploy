"""
网络连通性检查模块单元测试
"""

import pytest
from unittest.mock import Mock, patch, MagicMock
from src.network.connectivity_checker import (
    ConnectivityChecker,
    CheckType,
    CheckResult,
    InternalPingResult,
    HostConnectivityResult,
    generate_connectivity_report
)
from src.ssh_manager import SSHResult


def make_host_result(internal=True, dns=True, http=True, host="test-host"):
    """构造一台主机的连通性结果（内网互通 + DNS + HTTP 三项）"""
    return HostConnectivityResult(
        host=host,
        internal_ping=CheckResult(CheckType.INTERNAL_PING, internal, "OK" if internal else "Failed"),
        dns_check=CheckResult(CheckType.DNS, dns, "OK" if dns else "Failed"),
        http_check=CheckResult(CheckType.HTTP, http, "OK" if http else "Failed"),
    )


PING_OK_OUTPUT = "0% packet loss\nrtt min/avg/max/mdev = 10/11/12/1 ms"


class TestCheckResult:
    """CheckResult 测试"""

    def test_check_result_creation(self):
        """测试创建检查结果"""
        result = CheckResult(
            check_type=CheckType.INTERNAL_PING,
            success=True,
            message="内网互通正常",
            latency_ms=15.5
        )
        assert result.check_type == CheckType.INTERNAL_PING
        assert result.success is True
        assert result.message == "内网互通正常"
        assert result.latency_ms == 15.5

    def test_check_result_to_dict(self):
        """测试转换为字典"""
        result = CheckResult(
            check_type=CheckType.DNS,
            success=False,
            message="DNS解析失败",
            details={"error": "timeout"}
        )
        d = result.to_dict()
        assert d["check_type"] == "dns"
        assert d["success"] is False
        assert d["message"] == "DNS解析失败"
        assert d["details"]["error"] == "timeout"


class TestHostConnectivityResult:
    """HostConnectivityResult 测试"""

    def test_all_passed(self):
        """测试全部通过"""
        result = make_host_result()
        assert result.all_passed is True
        assert result.internal_passed is True
        assert result.external_passed is True

    def test_partial_passed(self):
        """测试部分通过：内网通、外网不通"""
        result = make_host_result(dns=False)
        assert result.all_passed is False
        assert result.internal_passed is True
        assert result.external_passed is False

    def test_internal_failed(self):
        """测试内网不通时整体不通过，即使外网正常"""
        result = make_host_result(internal=False)
        assert result.all_passed is False
        assert result.internal_passed is False
        assert result.external_passed is True

    def test_all_failed(self):
        """测试全部失败"""
        result = make_host_result(internal=False, dns=False, http=False)
        assert result.all_passed is False
        assert result.internal_passed is False
        assert result.external_passed is False

    def test_external_not_checked_counts_as_passed(self):
        """测试没做外网检查（离线环境）时外网视为通过"""
        result = HostConnectivityResult(
            host="test-host",
            internal_ping=CheckResult(CheckType.INTERNAL_PING, True, "OK")
        )
        assert result.external_passed is True
        assert result.all_passed is True

    def test_to_dict(self):
        """测试转换为字典"""
        result = HostConnectivityResult(
            host="test-host",
            internal_ping=CheckResult(CheckType.INTERNAL_PING, True, "OK", 10.0),
            internal_ping_details=[InternalPingResult("peer-host", True, 12.5, "连通")],
            dns_check=CheckResult(CheckType.DNS, True, "OK", 20.0),
            http_check=CheckResult(CheckType.HTTP, False, "Failed")
        )
        d = result.to_dict()
        assert d["host"] == "test-host"
        assert d["all_passed"] is False
        assert d["internal_ping"]["check_type"] == "internal_ping"
        assert d["internal_ping"]["success"] is True
        assert d["internal_ping_details"][0]["target_host"] == "peer-host"
        assert d["dns_check"]["success"] is True
        assert d["http_check"]["success"] is False


class TestConnectivityChecker:
    """ConnectivityChecker 测试"""

    @pytest.fixture
    def mock_ssh_manager(self):
        """创建 mock SSH 管理器"""
        manager = Mock()
        return manager

    @pytest.fixture
    def checker(self, mock_ssh_manager):
        """创建检查器实例"""
        return ConnectivityChecker(mock_ssh_manager)

    def test_check_internal_ping_success(self, checker, mock_ssh_manager):
        """测试内网互通检查成功（自己不 ping 自己）"""
        mock_result = Mock(spec=SSHResult)
        mock_result.success = True
        mock_result.stdout = PING_OK_OUTPUT
        mock_result.stderr = ""
        mock_ssh_manager.execute_on_host.return_value = mock_result

        result = checker.check_internal_ping("host1", "user", "pass", ["host1", "host2"])

        assert result.success is True
        assert result.check_type == CheckType.INTERNAL_PING
        assert "内网互通正常 (1/1)" in result.message
        assert result.latency_ms > 0
        assert mock_ssh_manager.execute_on_host.call_count == 1
        assert result.details["targets"][0].target_host == "host2"

    def test_check_internal_ping_failure(self, checker, mock_ssh_manager):
        """测试内网互通检查失败：ping 不通的节点计入不可达清单"""
        ok = Mock(spec=SSHResult, success=True, stdout=PING_OK_OUTPUT, stderr="")
        bad = Mock(spec=SSHResult, success=True,
                   stdout="ping: connect: Network is unreachable", stderr="")
        mock_ssh_manager.execute_on_host.side_effect = [ok, bad]

        result = checker.check_internal_ping("host1", "user", "pass", ["host1", "host2", "host3"])

        assert result.success is False
        assert "内网互通异常 (1/2)" in result.message
        assert "不可达: host3" in result.message
        assert result.details["failed_targets"] == ["host3"]

    def test_check_internal_ping_no_targets(self, checker, mock_ssh_manager):
        """测试没有内网目标时直接通过，不发命令"""
        result = checker.check_internal_ping("host1", "user", "pass", [])

        assert result.success is True
        mock_ssh_manager.execute_on_host.assert_not_called()

    def test_check_dns_resolution_success(self, checker, mock_ssh_manager):
        """测试 DNS 解析检查成功"""
        mock_result = Mock(spec=SSHResult)
        mock_result.success = True
        mock_result.stdout = """
PING www.baidu.com (110.242.68.66) 56(84) bytes of data.
64 bytes from 110.242.68.66: icmp_seq=1 ttl=52 time=20.1 ms

--- www.baidu.com ping statistics ---
3 packets transmitted, 3 received, 0% packet loss
rtt min/avg/max/mdev = 20.1/20.5/21.0/0.4 ms
"""
        mock_result.stderr = ""
        mock_ssh_manager.execute_on_host.return_value = mock_result

        result = checker.check_dns_resolution("test-host", "user", "pass")

        assert result.success is True
        assert result.check_type == CheckType.DNS

    def test_check_dns_resolution_failure(self, checker, mock_ssh_manager):
        """测试 DNS 解析失败"""
        mock_result = Mock(spec=SSHResult)
        mock_result.success = True
        mock_result.stdout = "ping: www.baidu.com: Name or service not known"
        mock_result.stderr = ""
        mock_ssh_manager.execute_on_host.return_value = mock_result

        result = checker.check_dns_resolution("test-host", "user", "pass")

        assert result.success is False
        assert "DNS解析失败" in result.message

    def test_check_http_connection_success(self, checker, mock_ssh_manager):
        """测试 HTTP 连接检查成功"""
        mock_result = Mock(spec=SSHResult)
        mock_result.success = True
        mock_result.stdout = "200"
        mock_result.stderr = ""
        mock_ssh_manager.execute_on_host.return_value = mock_result

        result = checker.check_http_connection("test-host", "user", "pass")

        assert result.success is True
        assert result.check_type == CheckType.HTTP
        assert "200" in result.message

    def test_check_http_connection_failure(self, checker, mock_ssh_manager):
        """测试 HTTP 连接失败"""
        mock_result = Mock(spec=SSHResult)
        mock_result.success = True
        mock_result.stdout = "500"
        mock_result.stderr = ""
        mock_ssh_manager.execute_on_host.return_value = mock_result

        result = checker.check_http_connection("test-host", "user", "pass")

        assert result.success is False
        assert "500" in result.message

    def test_check_host_parallel(self, checker, mock_ssh_manager):
        """测试单台主机的全部检查：内网互通 + DNS + HTTP"""
        def fake_execute(host, command, **kwargs):
            # 三项检查并行发出，不能靠调用顺序区分，按命令内容返回
            if "curl" in command:
                return Mock(spec=SSHResult, success=True, stdout="200", stderr="")
            return Mock(spec=SSHResult, success=True, stdout=PING_OK_OUTPUT, stderr="")
        mock_ssh_manager.execute_on_host.side_effect = fake_execute

        result = checker.check_host("host1", "user", "pass", all_hosts=["host1", "host2"])

        assert isinstance(result, HostConnectivityResult)
        assert result.host == "host1"
        # 内网 ping host2 一条 + DNS 一条 + HTTP 一条
        assert mock_ssh_manager.execute_on_host.call_count == 3
        assert result.all_passed is True
        assert result.dns_check.check_type == CheckType.DNS
        assert result.http_check.check_type == CheckType.HTTP
        assert len(result.internal_ping_details) == 1

    def test_parse_ping_latency(self, checker):
        """测试 ping 延迟解析"""
        output = "rtt min/avg/max/mdev = 10.5/11.2/12.0/0.5 ms"
        latency = checker._parse_ping_latency(output)
        assert latency == 11.2

    def test_parse_ping_error_destination_unreachable(self, checker):
        """测试 ping 错误解析 - 目标不可达"""
        output = "Destination Host Unreachable"
        error = checker._parse_ping_error(output)
        assert "不可达" in error

    def test_parse_ping_error_network_unreachable(self, checker):
        """测试 ping 错误解析 - 网络不可达"""
        output = "Network is unreachable"
        error = checker._parse_ping_error(output)
        assert "不可达" in error

    def test_parse_ping_error_packet_loss(self, checker):
        """测试 ping 错误解析 - 丢包"""
        output = "3 packets transmitted, 0 received, 100% packet loss"
        error = checker._parse_ping_error(output)
        assert "丢包" in error


class TestGenerateConnectivityReport:
    """报告生成测试"""

    def test_generate_report_all_passed(self):
        """测试生成全部通过的报告"""
        results = {
            "host1": make_host_result(host="host1"),
            "host2": make_host_result(host="host2"),
        }

        report = generate_connectivity_report(results)

        assert "# 网络连通性检查报告" in report
        assert "host1" in report
        assert "host2" in report
        assert "内网互通 2/2 通过" in report
        assert "外网连通 2/2 通过" in report
        assert "✅ 全部通过" in report
        assert "失败详情" not in report

    def test_generate_report_mixed_results(self):
        """测试生成混合结果的报告（内网全通、一台外网不通）"""
        results = {
            "host1": make_host_result(host="host1"),
            "host2": HostConnectivityResult(
                host="host2",
                internal_ping=CheckResult(CheckType.INTERNAL_PING, True, "OK"),
                dns_check=CheckResult(CheckType.DNS, False, "DNS failed"),
                http_check=CheckResult(CheckType.HTTP, False, "HTTP failed")
            ),
        }

        report = generate_connectivity_report(results)

        assert "内网互通 2/2 通过" in report
        assert "外网连通 1/2 通过" in report
        assert "⚠️ 内网正常/外网不通" in report
        assert "## 外网连通失败详情" in report
        assert "DNS failed" in report
        assert "HTTP failed" in report

    def test_generate_report_internal_failed(self):
        """测试内网不通时输出失败详情和互通矩阵"""
        results = {
            "host1": make_host_result(host="host1"),
            "host2": HostConnectivityResult(
                host="host2",
                internal_ping=CheckResult(CheckType.INTERNAL_PING, False, "内网互通异常 (0/1)，不可达: host1"),
                internal_ping_details=[InternalPingResult("host1", False, 0.0, "不通: 网络不可达")],
                dns_check=CheckResult(CheckType.DNS, True, "OK"),
                http_check=CheckResult(CheckType.HTTP, True, "OK"),
            ),
        }

        report = generate_connectivity_report(results)

        assert "内网互通 1/2 通过" in report
        assert "❌ 内网异常" in report
        assert "## 内网互通失败详情" in report
        assert "→ host1: 不通: 网络不可达" in report
        assert "## 内网互通矩阵" in report


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
