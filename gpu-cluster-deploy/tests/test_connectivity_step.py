"""
步骤 0a（节点连通性测试）的测试（离线）

用假的 ssh_manager 记录步骤发出的每一条命令，核对：节点上只执行一条查询命令、不使用 sudo；
登录用户和部署用户不同时各探测一次；登录失败、命令没有正常返回时判为失败并给出原因；
每次运行都执行。还核对了登记：--step 0a 能通过 ID 校验、归到网络类、不在任何阶段里。
"""

import inspect
import unittest
from unittest.mock import Mock

from src.models.cluster import ClusterConfig, NodeConfig
from src.ssh_manager import SSHResult
from src.steps import ALL_STEPS, STEP_MAP, StepCategory, get_step_category
from src.steps import step_0a_connectivity_test as step_0a
from src.steps.base import StepResult, StepStatus

HOSTS = ["10.0.0.1", "10.0.0.2"]
MARKER = step_0a.NodeConnectivityTest.MARKER


def not_connected(reason="Authentication failed"):
    """ssh_manager 在建连失败、命令根本没有执行时给出的结果"""
    return SSHResult(success=False, exit_code=-1, stdout="", stderr=f"无法建立SSH连接: {reason}", host="", command="")


def answered(stdout, exit_code=0, stderr=""):
    """命令执行了的返回值"""
    return SSHResult(success=exit_code == 0, exit_code=exit_code, stdout=stdout, stderr=stderr, host="", command="")


class FakeSSH:
    """按 (主机, 用户名) 应答；没有指定的一律正常返回，输出里的用户名就是请求登录的用户名"""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def execute_on_host(self, host, command, **kwargs):
        self.calls.append((host, command, kwargs))
        user = kwargs.get("username")
        answer = self.answers.get((host, user))
        if answer is not None:
            return answer
        stdout = f"{MARKER}\nnode-{host.rsplit('.', 1)[1]}\n{user}\n"
        return SSHResult(success=True, exit_code=0, stdout=stdout, stderr="", host=host, command=command)


def make_step(answers=None, deploy_user=None):
    ssh = FakeSSH(answers)
    config = ClusterConfig(
        name="t",
        nodes=[NodeConfig(hostname=f"node-{index}", ip=host, username="ubuntu") for index, host in enumerate(HOSTS)],
        deploy_user=deploy_user,
    )
    return step_0a.NodeConnectivityTest(config=config, ssh_manager=ssh, batch_executor=None, logger=Mock())


class TestLoginProbe(unittest.TestCase):
    def test_only_one_query_command_per_node_without_sudo(self):
        """节点上只执行探测命令本身；不经过 sudo"""
        step = make_step()
        result = step.execute(HOSTS)

        self.assertEqual(result.status, StepStatus.SUCCESS)
        self.assertEqual(result.message, "节点连通性测试完成，可登录: 2/2")
        self.assertEqual([(host, command) for host, command, _ in step.ssh_manager.calls],
                         [(host, step_0a.NodeConnectivityTest.PROBE) for host in HOSTS])
        for _, _, kwargs in step.ssh_manager.calls:
            self.assertFalse(kwargs["sudo"])
            self.assertEqual(kwargs["username"], "ubuntu")
        self.assertEqual(result.host_results["10.0.0.1"]["hostname"], "node-1")
        self.assertTrue(result.host_results["10.0.0.1"]["ok"])

    def test_deploy_user_is_probed_separately_when_it_differs(self):
        """后续步骤以部署用户登录；它和登录用户不同时，两个身份都要能登录"""
        step = make_step(deploy_user="root")
        result = step.execute(HOSTS)

        self.assertEqual(result.status, StepStatus.SUCCESS)
        for host in HOSTS:
            self.assertEqual([kwargs["username"] for h, _, kwargs in step.ssh_manager.calls if h == host],
                             ["ubuntu", "root"])

    def test_deploy_user_connectivity_failure_fails_the_step(self):
        """登录用户能连、部署用户连不上：不算可登录（2026-12-11 的"1/1 节点可达"假象）"""
        step = make_step({("10.0.0.2", "root"): not_connected()}, deploy_user="root")
        result = step.execute(HOSTS)

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertEqual(result.message, "节点连通性测试完成，可登录: 1/2")
        self.assertEqual(result.errors, ["10.0.0.2: 部署用户 root 登录失败: 无法建立SSH连接: Authentication failed"])
        self.assertFalse(result.host_results["10.0.0.2"]["ok"])
        self.assertTrue(result.host_results["10.0.0.1"]["ok"])

    def test_unreachable_node_fails_the_step_with_reason(self):
        step = make_step({("10.0.0.2", "ubuntu"): not_connected("No route to host")})
        result = step.execute(HOSTS)

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertEqual(result.errors, ["10.0.0.2: 登录用户 ubuntu 登录失败: 无法建立SSH连接: No route to host"])
        self.assertEqual(len(step.ssh_manager.calls), 2)        # 一台失败不影响继续探测其余节点
        self.assertTrue(step.logger.error.called)

    def test_empty_output_is_not_success(self):
        """命令回来了但没有输出：不能算连通，原因要与"连不上"区分开"""
        step = make_step({("10.0.0.1", "ubuntu"): answered("")})
        result = step.execute(HOSTS)

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertEqual(result.errors, ["10.0.0.1: 登录用户 ubuntu 的探测命令没有正常返回（退出码 0）: 无输出"])

    def test_marker_must_match_exactly(self):
        for stdout in (f"{MARKER}-extra\nnode-1\nubuntu\n", f" prefix {MARKER}\nnode-1\nubuntu\n",
                       "connectivity_ok=no\n", f"{MARKER}\nnode-1\n"):
            with self.subTest(stdout=stdout):
                step = make_step({("10.0.0.1", "ubuntu"): answered(stdout)})
                self.assertEqual(step.execute(HOSTS).status, StepStatus.FAILED)

    def test_failed_command_reports_stderr(self):
        step = make_step({("10.0.0.1", "ubuntu"): answered("", exit_code=127, stderr="bash: id: command not found\n")})
        error = step.execute(HOSTS).errors[0]
        self.assertEqual(error, "10.0.0.1: 登录用户 ubuntu 的探测命令没有正常返回（退出码 127）: bash: id: command not found")

    def test_no_nodes(self):
        step = make_step()
        self.assertEqual(step.execute([]).status, StepStatus.SUCCESS)


class TestRunsEveryTime(unittest.TestCase):
    def test_lifecycle_does_not_consult_is_configured(self):
        """只读检查没有"已配置"状态：设了 skip_if_configured 的步骤会被基类整步跳过（原则 10、20）"""
        step = make_step()
        step.is_configured = Mock(return_value=(True, "不该被问到"))
        step.execute = Mock(return_value=StepResult(step_id="0a", step_name="n", status=StepStatus.SUCCESS, message="ok"))
        step.post_check = Mock(return_value=True)

        self.assertEqual(step.run(HOSTS).status, StepStatus.SUCCESS)
        step.execute.assert_called_once_with(HOSTS)
        step.is_configured.assert_not_called()
        self.assertEqual(step_0a.NodeConnectivityTest.skip_if_configured, False)


class TestRegistration(unittest.TestCase):
    def test_id_resolves_to_the_step(self):
        self.assertIs(STEP_MAP["0a"], step_0a.NodeConnectivityTest)
        self.assertIn(step_0a.NodeConnectivityTest, ALL_STEPS)
        self.assertEqual(step_0a.NodeConnectivityTest.step_id, "0a")

    def test_categorised_as_network_in_both_tables(self):
        from src.deployment import step_adapter

        self.assertEqual(get_step_category("step_0a"), StepCategory.NETWORK)
        self.assertEqual(step_adapter.get_step_category("0a"), step_adapter.ModuleCategory.NETWORK)

    def test_not_in_any_phase(self):
        """只响应显式的 --step 0a；按阶段的完整部署不经过它"""
        from src.main import GPUClusterDeploy

        phase_source = inspect.getsource(GPUClusterDeploy.run_phase)
        for step_id in ("0a", "0b", "0c"):
            self.assertNotIn(f'"{step_id}"', phase_source)
        self.assertIn('"00"', phase_source)


if __name__ == "__main__":
    unittest.main()
