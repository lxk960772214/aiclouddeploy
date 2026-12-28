"""
GPU拓扑检查器
检查GPU与RDMA设备的NUMA亲和性和拓扑一致性
"""

import re
from typing import List, Dict, Any, Optional, Callable, Tuple
from dataclasses import dataclass, field

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent.parent))

from models.device_check import (
    GPUTopologyInfo, TopologyCheckResult, DeviceInfo, DeviceType, normalize_pci_address
)

# nvidia-smi topo -m 的表头带终端加粗转义序列
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class GPUTopologyChecker:
    """GPU拓扑检查器"""

    def __init__(self, execute_func: Optional[Callable] = None):
        """
        初始化拓扑检查器

        Args:
            execute_func: 执行远程命令的函数
        """
        self.execute_func = execute_func

    def check_node_topology(self, hostname: str) -> TopologyCheckResult:
        """
        检查单个节点的GPU拓扑

        Args:
            hostname: 节点主机名

        Returns:
            TopologyCheckResult: 拓扑检查结果
        """
        result = TopologyCheckResult(hostname=hostname)

        try:
            # 获取GPU拓扑信息
            result.gpu_topologies = self._get_gpu_topologies(hostname)

            # 检查NUMA一致性
            result.numa_consistency, numa_issues = self._check_numa_consistency(result.gpu_topologies)
            result.issues.extend(numa_issues)

            # 检查NVLink连接
            nvlink_issues = self._check_nvlink_connections(hostname, result.gpu_topologies)
            result.issues.extend(nvlink_issues)

        except Exception as e:
            result.issues.append(f"GPU拓扑检查失败: {str(e)}")

        return result

    def _get_gpu_topologies(self, hostname: str) -> List[GPUTopologyInfo]:
        """获取GPU拓扑信息"""
        topologies = []

        # 使用nvidia-smi获取GPU信息
        gpu_result = self._execute(
            hostname,
            "nvidia-smi --query-gpu=index,name,pci.bus_id --format=csv,noheader 2>/dev/null || true"
        )

        if not gpu_result.get("success"):
            return topologies

        # 每个节点只查一次：各 RDMA 设备的 NUMA 归属、GPU 之间的 NVLink 关系
        rdma_numa = self._get_rdma_numa_map(hostname)
        nvlink_peers, nvlink_active_links = self._get_nvlink_info(hostname)

        lines = gpu_result.get("stdout", "").strip().split("\n")

        for line in lines:
            if not line.strip():
                continue

            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue

            try:
                gpu_index = int(parts[0])
                gpu_name = parts[1]
                # nvidia-smi 的 PCI 地址是 16 位 domain 加大写，sysfs 是 4 位 domain 加小写
                pci_address = normalize_pci_address(parts[2])

                numa_node = self._read_numa_node(hostname, pci_address)

                # 与 GPU 同 NUMA 节点的 RDMA 设备（按 NUMA 亲和性判断连接关系）
                connected_rdma = (
                    [name for name, numa in rdma_numa.items() if numa == numa_node]
                    if numa_node >= 0 else []
                )

                topologies.append(GPUTopologyInfo(
                    gpu_index=gpu_index,
                    gpu_name=gpu_name,
                    pci_address=pci_address,
                    numa_node=numa_node,
                    connected_rdma=connected_rdma,
                    nvlink_connections=nvlink_peers.get(gpu_index, []),
                    nvlink_active_links=nvlink_active_links.get(gpu_index, 0)
                ))

            except (ValueError, IndexError):
                continue

        return topologies

    def _read_numa_node(self, hostname: str, pci_address: str) -> int:
        """读 PCI 设备所在的 NUMA 节点，读不到返回 -1"""
        numa_result = self._execute(
            hostname,
            f"cat /sys/bus/pci/devices/{pci_address}/numa_node 2>/dev/null || echo -1"
        )

        if numa_result.get("success"):
            try:
                return int(numa_result.get("stdout", "-1").strip())
            except ValueError:
                return -1
        return -1

    def _get_rdma_numa_map(self, hostname: str) -> Dict[str, int]:
        """取节点上全部 RDMA 设备的 NUMA 归属：{设备名: NUMA 节点}，读不到为 -1"""
        numa_map: Dict[str, int] = {}

        rdma_result = self._execute(
            hostname,
            "ls -1 /sys/class/infiniband/ 2>/dev/null || true"
        )

        if not rdma_result.get("success"):
            return numa_map

        rdma_devices = rdma_result.get("stdout", "").strip().split("\n")
        rdma_devices = [d.strip() for d in rdma_devices if d.strip()]

        for rdma_name in rdma_devices:
            pci_result = self._execute(
                hostname,
                f"readlink -f /sys/class/infiniband/{rdma_name}/device 2>/dev/null | xargs basename 2>/dev/null || true"
            )

            rdma_pci = pci_result.get("stdout", "").strip() if pci_result.get("success") else ""
            numa_map[rdma_name] = self._read_numa_node(hostname, rdma_pci) if rdma_pci else -1

        return numa_map

    def _get_nvlink_info(self, hostname: str) -> Tuple[Dict[int, List[int]], Dict[int, int]]:
        """
        取节点上 GPU 之间的 NVLink 关系

        Returns:
            (GPU编号 → NVLink 直连的对端 GPU 列表, GPU编号 → 激活的 NVLink 链路条数)

        对端关系来自 nvidia-smi topo -m 的矩阵（单元格 NV# 表示两块 GPU 之间有 NVLink），
        每个节点一条命令。旧实现逐卡跑 nvlink --status 再匹配 "to GPU N"，而该命令的输出是
        "Link N: 26.562 GB/s"，不带对端，从来没有匹配成功过。矩阵里读不出任何 NVLink 时，
        再用 nvlink --status 统计每块 GPU 激活的链路数，作为"有没有 NVLink"的兜底。
        """
        peers = self._parse_nvlink_matrix(
            self._execute(hostname, "nvidia-smi topo -m 2>/dev/null || true")
        )

        active_links: Dict[int, int] = {}
        if not any(peers.values()):
            active_links = self._parse_nvlink_status(
                self._execute(hostname, "nvidia-smi nvlink --status 2>/dev/null || true")
            )

        return peers, active_links

    @staticmethod
    def _parse_nvlink_matrix(result: Dict[str, Any]) -> Dict[int, List[int]]:
        """解析 nvidia-smi topo -m：{GPU编号: NVLink 直连的对端 GPU 列表}"""
        peers: Dict[int, List[int]] = {}
        if not result.get("success"):
            return peers

        lines = [_ANSI_RE.sub("", line) for line in (result.get("stdout") or "").splitlines()]
        header = next((line for line in lines if re.search(r"\bGPU0\b", line)), None)
        if header is None:
            return peers

        # 表头除 GPU 列外还有 NIC 列和 CPU/NUMA Affinity 列，只按位置取 GPU 列
        gpu_columns = [(i, int(m.group(1))) for i, cell in enumerate(header.split())
                       if (m := re.fullmatch(r"GPU(\d+)", cell))]

        for line in lines:
            m = re.match(r"GPU(\d+)\s", line)
            if not m:
                continue
            cells = line.split()
            # 数据行首格是行名，所以表头第 i 列对应数据行第 i+1 格
            peers[int(m.group(1))] = [
                peer for i, peer in gpu_columns
                if i + 1 < len(cells) and cells[i + 1].upper().startswith("NV")
            ]

        return peers

    @staticmethod
    def _parse_nvlink_status(result: Dict[str, Any]) -> Dict[int, int]:
        """解析 nvidia-smi nvlink --status：{GPU编号: 激活的链路条数}

        未激活的链路印的是 <inactive>，不计入
        """
        counts: Dict[int, int] = {}
        if not result.get("success"):
            return counts

        current = None
        for line in (result.get("stdout") or "").splitlines():
            m = re.match(r"\s*GPU\s+(\d+):", line)
            if m:
                current = int(m.group(1))
                counts.setdefault(current, 0)
            elif current is not None and re.search(r"Link\s+\d+:\s*[\d.]+\s*GB/s", line):
                counts[current] += 1

        return counts

    def _check_numa_consistency(
        self,
        topologies: List[GPUTopologyInfo]
    ) -> Tuple[bool, List[str]]:
        """
        检查NUMA一致性

        Returns:
            (是否一致, 问题列表)
        """
        issues = []

        if not topologies:
            return True, issues

        # 检查所有GPU是否在有效NUMA节点上
        invalid_numa_gpus = [
            t for t in topologies if t.numa_node < 0
        ]

        if invalid_numa_gpus:
            gpu_names = [f"GPU{t.gpu_index}" for t in invalid_numa_gpus]
            issues.append(f"以下GPU没有有效的NUMA节点: {', '.join(gpu_names)}")

        # 检查NUMA节点分布是否均匀
        numa_counts: Dict[int, int] = {}
        for t in topologies:
            if t.numa_node >= 0:
                numa_counts[t.numa_node] = numa_counts.get(t.numa_node, 0) + 1

        if numa_counts:
            counts = list(numa_counts.values())
            max_count = max(counts)
            min_count = min(counts)

            # 如果NUMA分布不均匀（差异超过1）
            if max_count - min_count > 1:
                issues.append(
                    f"GPU NUMA分布不均匀: {numa_counts}"
                )

        # 检查每个GPU是否有连接的RDMA设备
        gpus_without_rdma = [
            t for t in topologies
            if t.numa_node >= 0 and not t.connected_rdma
        ]

        if gpus_without_rdma:
            gpu_names = [f"GPU{t.gpu_index}" for t in gpus_without_rdma]
            issues.append(f"以下GPU没有同NUMA的RDMA设备: {', '.join(gpu_names)}")

        return len(issues) == 0, issues

    def _check_nvlink_connections(
        self,
        hostname: str,
        topologies: List[GPUTopologyInfo]
    ) -> List[str]:
        """检查NVLink连接"""
        issues = []

        if len(topologies) < 2:
            return issues

        # 检查NVLink连接的对称性
        for t in topologies:
            for connected_idx in t.nvlink_connections:
                # 检查连接的GPU是否也连接回来
                connected_gpu = next(
                    (gt for gt in topologies if gt.gpu_index == connected_idx),
                    None
                )

                if connected_gpu and t.gpu_index not in connected_gpu.nvlink_connections:
                    issues.append(
                        f"NVLink连接不对称: GPU{t.gpu_index} -> GPU{connected_idx} "
                        f"但GPU{connected_idx}没有连接到GPU{t.gpu_index}"
                    )

        # 检查是否所有GPU都有NVLink连接（多GPU系统）。
        # 只有"部分 GPU 没有"才算问题；整机都没有是 PCIe 卡机型的正常形态，不告警
        gpus_without_nvlink = [
            t for t in topologies
            if not t.nvlink_connections and t.nvlink_active_links == 0
        ]

        if gpus_without_nvlink and len(gpus_without_nvlink) < len(topologies):
            gpu_names = [f"GPU{t.gpu_index}" for t in gpus_without_nvlink]
            issues.append(f"以下GPU没有NVLink连接: {', '.join(gpu_names)}")

        return issues

    def _execute(self, hostname: str, command: str) -> Dict[str, Any]:
        """执行远程命令"""
        if self.execute_func:
            return self.execute_func(hostname, command)

        return {
            "success": False,
            "stdout": "",
            "stderr": "No execute function provided",
            "error": "No execute function provided"
        }

    def check_cluster_topology(
        self,
        hostnames: List[str]
    ) -> Dict[str, TopologyCheckResult]:
        """
        检查集群所有节点的GPU拓扑

        Args:
            hostnames: 节点主机名列表

        Returns:
            字典，key为主机名，value为拓扑检查结果
        """
        results = {}

        for hostname in hostnames:
            results[hostname] = self.check_node_topology(hostname)

        return results

    def compare_cluster_topology(
        self,
        hostnames: List[str]
    ) -> Dict[str, Any]:
        """
        比较集群各节点的GPU拓扑一致性

        Args:
            hostnames: 节点主机名列表

        Returns:
            比较结果
        """
        cluster_results = self.check_cluster_topology(hostnames)

        # 收集每个节点的GPU数量
        gpu_counts = {
            hostname: len(result.gpu_topologies)
            for hostname, result in cluster_results.items()
        }

        # 检查GPU数量是否一致
        counts = list(gpu_counts.values())
        consistent_gpu_count = len(set(counts)) == 1 if counts else True

        # 收集NUMA配置
        numa_configs = {}
        for hostname, result in cluster_results.items():
            numa_configs[hostname] = [
                t.numa_node for t in result.gpu_topologies
            ]

        # 检查NUMA配置是否一致
        numa_values = list(numa_configs.values())
        consistent_numa = all(config == numa_values[0] for config in numa_values) if numa_values else True

        # 收集所有问题
        all_issues = {}
        for hostname, result in cluster_results.items():
            if result.issues:
                all_issues[hostname] = result.issues

        return {
            "consistent_gpu_count": consistent_gpu_count,
            "consistent_numa": consistent_numa,
            "gpu_counts": gpu_counts,
            "numa_configs": numa_configs,
            "issues_by_node": all_issues,
            "total_issues": sum(len(issues) for issues in all_issues.values())
        }


def check_gpu_topology(
    hostname: str,
    execute_func: Callable
) -> TopologyCheckResult:
    """检查GPU拓扑的便捷函数"""
    checker = GPUTopologyChecker(execute_func=execute_func)
    return checker.check_node_topology(hostname)
