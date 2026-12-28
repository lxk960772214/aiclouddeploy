"""
设备检查模块单元测试
"""

import os
import re
import sys
import unittest
from datetime import datetime
from unittest.mock import Mock, MagicMock

# 添加src到路径
sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), "..", "src")))

from models.device_check import (
    DeviceInfo, DeviceType, DeviceStatus, ConsistencyLevel,
    NodeDeviceSnapshot, DeviceDifference, ConsistencyReport,
    DeviceCheckConfig, GPUTopologyInfo, TopologyCheckResult, FixSuggestion,
    normalize_pci_address
)
from network.device_checker import DeviceConsistencyChecker
from network.fix_suggestions import FixSuggestionGenerator
from network.gpu_topo_checker import GPUTopologyChecker


class TestDeviceModels(unittest.TestCase):
    """设备数据模型测试"""

    def test_device_info_creation(self):
        """测试DeviceInfo创建"""
        device = DeviceInfo(
            name="mlx5_0",
            device_type=DeviceType.RDMA,
            pci_address="0000:17:00.0",
            numa_node=0
        )
        self.assertEqual(device.name, "mlx5_0")
        self.assertEqual(device.device_type, DeviceType.RDMA)
        self.assertEqual(device.numa_node, 0)

    def test_device_info_to_dict(self):
        """测试DeviceInfo序列化"""
        device = DeviceInfo(
            name="mlx5_0",
            device_type=DeviceType.RDMA,
            pci_address="0000:17:00.0"
        )
        d = device.to_dict()
        self.assertEqual(d["name"], "mlx5_0")
        self.assertEqual(d["device_type"], "rdma")

    def test_node_device_snapshot(self):
        """测试NodeDeviceSnapshot"""
        snapshot = NodeDeviceSnapshot(
            hostname="node01",
            timestamp=datetime.now().isoformat()
        )
        snapshot.rdma_devices.append(DeviceInfo(
            name="mlx5_0", device_type=DeviceType.RDMA
        ))
        snapshot.rdma_devices.append(DeviceInfo(
            name="mlx5_1", device_type=DeviceType.RDMA
        ))

        self.assertEqual(snapshot.hostname, "node01")
        self.assertEqual(len(snapshot.rdma_devices), 2)
        self.assertEqual(snapshot.device_count["rdma"], 2)

    def test_device_difference(self):
        """测试DeviceDifference"""
        diff = DeviceDifference(
            device_type=DeviceType.RDMA,
            device_name="mlx5_2",
            status=DeviceStatus.MISSING,
            affected_nodes=["node02", "node03"],
            details="设备缺失"
        )
        self.assertEqual(diff.status, DeviceStatus.MISSING)
        self.assertEqual(len(diff.affected_nodes), 2)

    def test_consistency_report(self):
        """测试ConsistencyReport"""
        report = ConsistencyReport(
            cluster_name="test-cluster",
            check_time=datetime.now().isoformat(),
            overall_level=ConsistencyLevel.CONSISTENT
        )

        # 添加节点快照
        for i in range(3):
            snapshot = NodeDeviceSnapshot(
                hostname=f"node0{i}",
                timestamp=datetime.now().isoformat()
            )
            report.node_snapshots.append(snapshot)

        self.assertEqual(report.node_count, 3)
        self.assertEqual(report.difference_count, 0)

    def test_device_check_config_defaults(self):
        """测试DeviceCheckConfig默认值"""
        config = DeviceCheckConfig()
        self.assertTrue(config.enabled)
        self.assertTrue(config.check_rdma)
        self.assertTrue(config.check_ethernet)
        self.assertEqual(config.tolerance_level, "strict")


class TestDeviceConsistencyChecker(unittest.TestCase):
    """设备一致性检查器测试"""

    def _create_mock_execute_func(self, mock_data: dict):
        """创建模拟执行函数"""
        def mock_execute(hostname: str, command: str):
            # 根据命令返回模拟数据
            for key, value in mock_data.items():
                if key in command:
                    return {"success": True, "stdout": value}
            return {"success": False, "stdout": "", "stderr": "Not found"}

        return mock_execute

    def test_check_cluster_consistent(self):
        """测试检查一致的集群"""
        # 模拟所有节点有相同的设备
        mock_data = {
            "ls -1 /sys/class/infiniband/": "mlx5_0\nmlx5_1\nmlx5_2",
            "ls -1 /sys/class/net/": "lo\neth0\neth1\nens4f0\nens4f1",
            "nvidia-smi": "0, NVIDIA A100, 0000:17:00.0, 535.104.05",
        }

        checker = DeviceConsistencyChecker(
            execute_func=self._create_mock_execute_func(mock_data)
        )

        report = checker.check_cluster(["node01", "node02"])

        # 验证报告基本结构
        self.assertEqual(report.node_count, 2)
        self.assertIsNotNone(report.overall_level)

    def test_quick_check(self):
        """测试快速检查"""
        mock_data = {
            "ls -1 /sys/class/infiniband/": "mlx5_0\nmlx5_1",
            "ls -1 /sys/class/net/": "lo\neth0",
            "nvidia-smi": "0, NVIDIA A100, 0000:17:00.0",
        }

        checker = DeviceConsistencyChecker(
            execute_func=self._create_mock_execute_func(mock_data)
        )

        summary = checker.quick_check(["node01"])

        self.assertIn("consistent", summary)
        self.assertIn("level", summary)
        self.assertEqual(summary["node_count"], 1)

    # ---- 设备编号连续性检查 ----

    @staticmethod
    def _snapshot(hostname, names, device_type=DeviceType.RDMA):
        """构造只含一种设备类型的节点快照"""
        snapshot = NodeDeviceSnapshot(hostname=hostname, timestamp=datetime.now().isoformat())
        devices = [DeviceInfo(name=n, device_type=device_type) for n in names]
        if device_type == DeviceType.RDMA:
            snapshot.rdma_devices = devices
        elif device_type == DeviceType.GPU:
            snapshot.gpu_devices = devices
        return snapshot

    def test_sequence_ignores_separately_numbered_device(self):
        """回归：8 张 rail 卡 mlx5_0~7 之外另有一张单独编号的卡，不算缺卡"""
        names = [f"mlx5_{i}" for i in range(8)] + ["mlx5_14"]
        snapshots = [self._snapshot(h, names) for h in ("node01", "node02", "node03")]

        diffs = DeviceConsistencyChecker()._check_device_sequence(
            snapshots, DeviceType.RDMA, "rdma_devices")

        self.assertEqual(diffs, [])

    def test_sequence_reports_single_missing_index(self):
        """固定命名下中间缺一张卡（缺 mlx5_4）要能报出来"""
        names = [f"mlx5_{i}" for i in range(8) if i != 4]

        diffs = DeviceConsistencyChecker()._check_device_sequence(
            [self._snapshot("node01", names)], DeviceType.RDMA, "rdma_devices")

        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].status, DeviceStatus.MISMATCH)
        self.assertEqual(diffs[0].affected_nodes, ["node01"])
        self.assertIn("缺少索引 4", diffs[0].details)

    def test_check_cluster_rail_plus_extra_device_is_consistent(self):
        """端到端：各节点设备完全相同（rail 卡 + 单独编号的卡）时判为一致"""
        mock_data = {
            "ls -1 /sys/class/infiniband/": "\n".join([f"mlx5_{i:02d}" for i in range(8)] + ["mlx5_14"]),
            "ls -1 /sys/class/net/": "lo\neth2\nusb0\n" + "\n".join(f"eth{i:02d}" for i in range(8)),
            "nvidia-smi": "\n".join(
                f"{i}, NVIDIA H100 80GB HBM3, 0000:{i:02d}:00.0, 590.44.01" for i in range(8)),
        }
        checker = DeviceConsistencyChecker(execute_func=self._create_mock_execute_func(mock_data))

        report = checker.check_cluster(["node01", "node02", "node03"])

        self.assertEqual(report.overall_level, ConsistencyLevel.CONSISTENT)
        self.assertEqual(report.difference_count, 0)


class TestFixSuggestionGenerator(unittest.TestCase):
    """修复建议生成器测试"""

    def setUp(self):
        """初始化生成器"""
        self.generator = FixSuggestionGenerator()

    def test_generate_missing_device_suggestion(self):
        """测试生成缺失设备建议"""
        report = ConsistencyReport(
            cluster_name="test-cluster",
            check_time=datetime.now().isoformat(),
            overall_level=ConsistencyLevel.INCONSISTENT
        )

        diff = DeviceDifference(
            device_type=DeviceType.RDMA,
            device_name="mlx5_2",
            status=DeviceStatus.MISSING,
            affected_nodes=["node02"],
            details="设备缺失"
        )
        report.differences.append(diff)

        suggestions = self.generator.generate_suggestions(report)

        self.assertEqual(len(suggestions), 1)
        self.assertIn("mlx5_2", suggestions[0].action)
        self.assertEqual(suggestions[0].risk_level, "high")

    def test_generate_extra_device_suggestion(self):
        """测试生成多余设备建议"""
        report = ConsistencyReport(
            cluster_name="test-cluster",
            check_time=datetime.now().isoformat(),
            overall_level=ConsistencyLevel.WARNING
        )

        diff = DeviceDifference(
            device_type=DeviceType.ETHERNET,
            device_name="eth3",
            status=DeviceStatus.EXTRA,
            affected_nodes=["node03"],
            details="多余设备"
        )
        report.differences.append(diff)

        suggestions = self.generator.generate_suggestions(report)

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0].risk_level, "low")

    def test_priority_ordering(self):
        """测试优先级排序"""
        report = ConsistencyReport(
            cluster_name="test-cluster",
            check_time=datetime.now().isoformat(),
            overall_level=ConsistencyLevel.INCONSISTENT
        )

        # 添加多个差异，不同优先级
        report.differences.append(DeviceDifference(
            device_type=DeviceType.ETHERNET,
            device_name="eth3",
            status=DeviceStatus.EXTRA,
            affected_nodes=["node01"]
        ))
        report.differences.append(DeviceDifference(
            device_type=DeviceType.GPU,
            device_name="GPU1",
            status=DeviceStatus.MISSING,
            affected_nodes=["node02"]
        ))
        report.differences.append(DeviceDifference(
            device_type=DeviceType.RDMA,
            device_name="mlx5_0",
            status=DeviceStatus.MISSING,
            affected_nodes=["node01", "node02"]
        ))

        suggestions = self.generator.generate_suggestions(report)

        # 验证排序：缺失设备优先级高于多余设备
        self.assertEqual(suggestions[0].device_difference.status, DeviceStatus.MISSING)
        self.assertEqual(suggestions[-1].device_difference.status, DeviceStatus.EXTRA)

    def test_generate_report(self):
        """测试生成报告"""
        report = ConsistencyReport(
            cluster_name="test-cluster",
            check_time=datetime.now().isoformat(),
            overall_level=ConsistencyLevel.INCONSISTENT
        )

        diff = DeviceDifference(
            device_type=DeviceType.RDMA,
            device_name="mlx5_2",
            status=DeviceStatus.MISSING,
            affected_nodes=["node02"],
            details="设备缺失"
        )
        report.differences.append(diff)

        suggestions = self.generator.generate_suggestions(report)
        report_text = self.generator.generate_report(suggestions)

        self.assertIn("设备修复建议报告", report_text)
        self.assertIn("mlx5_2", report_text)


class TestGPUTopologyInfo(unittest.TestCase):
    """GPU拓扑信息测试"""

    def test_topology_info_creation(self):
        """测试拓扑信息创建"""
        topo = GPUTopologyInfo(
            gpu_index=0,
            gpu_name="NVIDIA A100-SXM4-80GB",
            pci_address="0000:17:00.0",
            numa_node=0,
            connected_rdma=["mlx5_0", "mlx5_1"],
            nvlink_connections=[1, 2]
        )

        self.assertEqual(topo.gpu_index, 0)
        self.assertEqual(len(topo.connected_rdma), 2)
        self.assertEqual(len(topo.nvlink_connections), 2)

    def test_topology_info_to_dict(self):
        """测试拓扑信息序列化"""
        topo = GPUTopologyInfo(
            gpu_index=0,
            gpu_name="NVIDIA A100",
            pci_address="0000:17:00.0",
            numa_node=0
        )

        d = topo.to_dict()
        self.assertEqual(d["gpu_index"], 0)
        self.assertEqual(d["gpu_name"], "NVIDIA A100")


class TestTopologyCheckResult(unittest.TestCase):
    """拓扑检查结果测试"""

    def test_topology_result(self):
        """测试拓扑检查结果"""
        result = TopologyCheckResult(hostname="node01")
        result.gpu_topologies.append(GPUTopologyInfo(
            gpu_index=0,
            gpu_name="NVIDIA A100",
            pci_address="0000:17:00.0",
            numa_node=0
        ))
        result.issues.append("GPU NUMA分布不均匀")

        self.assertEqual(result.hostname, "node01")
        self.assertEqual(len(result.gpu_topologies), 1)
        self.assertEqual(len(result.issues), 1)


class TestGPUTopologyChecker(unittest.TestCase):
    """GPU 拓扑检查器

    夹具取自真实集群（H100 ×8、驱动 580）：nvidia-smi 的 PCI 地址是 16 位 domain 加大写，
    topo -m 的表头带 ANSI 加粗转义并含 NIC 列。假执行器的 sysfs 只认归一化后的地址。
    """

    GPU_PCI = ["18", "2A", "3A", "5D", "84", "8B", "91", "E4"]          # nvidia-smi 口径（大写）
    RDMA_PCI = ["19", "29", "3B", "5C", "85", "8A", "A1", "B1", "C1"]
    NUMA0_BUSES = {"18", "2a", "3a", "5d", "19", "29", "3b", "5c"}

    @classmethod
    def _topo_text(cls, without_nvlink=()):
        """按真实格式造 nvidia-smi topo -m 的输出"""
        n = len(cls.GPU_PCI)
        header = ("\t\x1b[4m" + "\t".join(f"GPU{i}" for i in range(n))
                  + "\tNIC0\tNIC1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\x1b[0m")
        rows = [header]
        for i in range(n):
            cells = [
                " X " if i == j else "SYS" if (i in without_nvlink or j in without_nvlink) else "NV18"
                for j in range(n)
            ]
            rows.append(f"GPU{i}\t" + "\t".join(cells) + "\tPIX\tNODE\t0-47\t0\t\tN/A")
        rows += ["NIC0\tPIX\tNODE\t X \tNODE", "", "Legend:", "  X    = Self",
                 "  NV18 = Connection traversing a bonded set of 18 NVLinks"]
        return "\n".join(rows)

    @classmethod
    def _make_execute(cls, topo_text=None, nvlink_status=""):
        """造假执行器：sysfs 只认小写、4 位 domain 的地址，不归一化就读不到 NUMA"""
        def execute(hostname, command):
            if command.startswith("nvidia-smi topo -m"):
                return {"success": True, "stdout": cls._topo_text() if topo_text is None else topo_text}
            if command.startswith("nvidia-smi nvlink --status"):
                return {"success": True, "stdout": nvlink_status}
            if command.startswith("nvidia-smi --query-gpu=index,name,pci.bus_id --format=csv"):
                return {"success": True, "stdout": "\n".join(
                    f"{i}, NVIDIA H100 80GB HBM3, 00000000:{pci}:00.0" for i, pci in enumerate(cls.GPU_PCI))}
            if command.startswith("ls -1 /sys/class/infiniband/"):
                return {"success": True, "stdout": "\n".join(f"mlx5_{i:02d}" for i in range(len(cls.RDMA_PCI)))}

            match = re.search(r"readlink -f /sys/class/infiniband/mlx5_(\d+)/device", command)
            if match:
                pci = cls.RDMA_PCI[int(match.group(1))].lower()
                return {"success": True, "stdout": f"0000:{pci}:00.0"}

            match = re.search(r"/sys/bus/pci/devices/([0-9A-Za-z:.]+)/numa_node", command)
            if match:
                address = match.group(1)
                if not re.fullmatch(r"0000:[0-9a-f]{2}:00\.0", address):
                    return {"success": True, "stdout": "-1"}
                return {"success": True, "stdout": "0" if address.split(":")[1] in cls.NUMA0_BUSES else "1"}

            return {"success": False, "stdout": "", "stderr": f"unexpected command: {command}"}
        return execute

    def test_normalize_pci_address(self):
        """nvidia-smi 的 PCI 地址归一成 sysfs 口径"""
        self.assertEqual(normalize_pci_address("00000000:2A:00.0"), "0000:2a:00.0")
        self.assertEqual(normalize_pci_address("0000:1B:00.0"), "0000:1b:00.0")
        self.assertEqual(normalize_pci_address("2A:00.0"), "0000:2a:00.0")
        self.assertEqual(normalize_pci_address("0000:18:00.0"), "0000:18:00.0")

    def test_node_topology_on_nvlink_h100(self):
        """回归：健康的 H100 节点不能报"GPU 没有有效 NUMA 节点 / 没有 NVLink 连接\""""
        checker = GPUTopologyChecker(execute_func=self._make_execute())

        result = checker.check_node_topology("node033")

        self.assertEqual(result.issues, [])
        self.assertEqual([t.numa_node for t in result.gpu_topologies], [0, 0, 0, 0, 1, 1, 1, 1])
        for t in result.gpu_topologies:
            self.assertEqual(t.pci_address, f"0000:{self.GPU_PCI[t.gpu_index].lower()}:00.0")
            self.assertEqual(t.nvlink_connections, [i for i in range(8) if i != t.gpu_index])
            self.assertEqual(len(t.connected_rdma), 4 if t.numa_node == 0 else 5)

    def test_node_topology_reports_partial_nvlink(self):
        """只有部分 GPU 没有 NVLink 才算问题"""
        checker = GPUTopologyChecker(
            execute_func=self._make_execute(topo_text=self._topo_text(without_nvlink=(7,))))

        result = checker.check_node_topology("node01")

        self.assertEqual(len(result.issues), 1)
        self.assertIn("以下GPU没有NVLink连接: GPU7", result.issues[0])

    def test_node_topology_pcie_only_is_not_an_issue(self):
        """整机都没有 NVLink（PCIe 卡机型）是正常形态，不告警"""
        topo = self._topo_text(without_nvlink=range(8))
        status = "GPU 0: NVIDIA GeForce RTX 4090 (UUID: GPU-x)\n\t Link 0: <inactive>\n"
        checker = GPUTopologyChecker(execute_func=self._make_execute(topo_text=topo, nvlink_status=status))

        result = checker.check_node_topology("node01")

        self.assertFalse(any("NVLink" in issue for issue in result.issues))

    def test_nvlink_falls_back_to_status_when_matrix_unreadable(self):
        """topo -m 解析不出对端时，用 nvlink --status 的激活链路数判断有无 NVLink"""
        status = "\n".join(
            f"GPU {i}: NVIDIA H100 80GB HBM3 (UUID: GPU-x)\n"
            + "\n".join(f"\t Link {k}: 26.562 GB/s" for k in range(18))
            for i in range(8)
        )
        checker = GPUTopologyChecker(execute_func=self._make_execute(
            topo_text="(nvidia-smi topo 不可用)", nvlink_status=status))

        result = checker.check_node_topology("node01")

        self.assertTrue(all(t.nvlink_active_links == 18 for t in result.gpu_topologies))
        self.assertFalse(any("NVLink" in issue for issue in result.issues))

    def test_parse_nvlink_status_counts_active_links_only(self):
        """未激活的链路（<inactive>）不计入"""
        status = ("GPU 0: NVIDIA H100 80GB HBM3 (UUID: GPU-a)\n\t Link 0: 26.562 GB/s\n\t Link 1: <inactive>\n"
                  "GPU 1: NVIDIA H100 80GB HBM3 (UUID: GPU-b)\n\t Link 0: 26.562 GB/s\n\t Link 2: 26.562 GB/s\n")

        counts = GPUTopologyChecker._parse_nvlink_status({"success": True, "stdout": status})

        self.assertEqual(counts, {0: 1, 1: 2})

    def test_numa_lookup_uses_normalized_pci_address(self):
        """不归一化 PCI 地址时 sysfs 读不到，NUMA 全是 -1（旧 bug 的表现）"""
        raw_checker = GPUTopologyChecker(execute_func=self._make_execute())
        # 让归一化失效，模拟旧实现直接拿 nvidia-smi 的地址去读
        import network.gpu_topo_checker as module
        original = module.normalize_pci_address
        module.normalize_pci_address = lambda address: address
        try:
            result = raw_checker.check_node_topology("node01")
        finally:
            module.normalize_pci_address = original

        self.assertTrue(all(t.numa_node == -1 for t in result.gpu_topologies))
        self.assertTrue(any("没有有效的NUMA节点" in issue for issue in result.issues))


if __name__ == "__main__":
    unittest.main()
