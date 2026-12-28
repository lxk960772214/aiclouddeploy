"""
RDMA设备类型检测器 - 自动检测RoCE/InfiniBand设备类型
"""

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, List, Dict, Tuple, Any, TYPE_CHECKING

if TYPE_CHECKING:
    from src.ssh_manager import SSHManager

logger = logging.getLogger(__name__)


class RDMADeviceType(Enum):
    """RDMA设备类型"""
    INFINIBAND = "infiniband"
    ROCE = "roce"
    ROCEV2 = "rocev2"
    UNKNOWN = "unknown"

    def __str__(self):
        return self.value


@dataclass
class RDMADeviceInfo:
    """RDMA设备信息"""
    device_name: str
    device_type: RDMADeviceType
    transport: str = ""
    state: str = ""
    physical_state: str = ""
    link_layer: str = ""
    netdev: str = ""
    port: int = 1
    rate: str = ""
    fw_ver: str = ""
    board_id: str = ""

    def to_dict(self) -> Dict:
        return {
            "device_name": self.device_name,
            "device_type": str(self.device_type),
            "transport": self.transport,
            "state": self.state,
            "physical_state": self.physical_state,
            "link_layer": self.link_layer,
            "netdev": self.netdev,
            "port": self.port,
            "rate": self.rate,
            "fw_ver": self.fw_ver,
            "board_id": self.board_id
        }


class RDMADetector:
    """RDMA设备类型检测器

    支持多种检测方法：
    1. /sys/class/infiniband/{device}/transport
    2. ibv_devinfo -v
    3. rdma link show
    """

    def __init__(self, ssh_manager: Optional["SSHManager"] = None):
        """
        初始化检测器

        Args:
            ssh_manager: SSH管理器实例
        """
        self.ssh_manager = ssh_manager

    def detect_device_type(self, host: str, device: str) -> RDMADeviceInfo:
        """
        检测RDMA设备类型

        Args:
            host: 主机名或IP
            device: RDMA设备名称

        Returns:
            RDMADeviceInfo对象
        """
        device_info = RDMADeviceInfo(
            device_name=device,
            device_type=RDMADeviceType.UNKNOWN
        )

        # 方法1: 通过sysfs检测
        if self._detect_via_sysfs(host, device, device_info):
            logger.debug(f"[{host}] {device}: 通过sysfs检测为 {device_info.device_type}")
            return device_info

        # 方法2: 通过ibv_devinfo检测
        if self._detect_via_ibv_devinfo(host, device, device_info):
            logger.debug(f"[{host}] {device}: 通过ibv_devinfo检测为 {device_info.device_type}")
            return device_info

        # 方法3: 通过rdma link检测
        if self._detect_via_rdma_link(host, device, device_info):
            logger.debug(f"[{host}] {device}: 通过rdma link检测为 {device_info.device_type}")
            return device_info

        logger.warning(f"[{host}] {device}: 无法确定设备类型")
        return device_info

    def _detect_via_sysfs(self, host: str, device: str, info: RDMADeviceInfo) -> bool:
        """通过sysfs检测设备类型

        关键判断：使用 link_layer 而不是 transport 来区分 InfiniBand 和 RoCE
        - link_layer: InfiniBand -> 真正的 InfiniBand 网络
        - link_layer: Ethernet -> RoCE (RDMA over Converged Ethernet)

        注意：transport 对于 RoCE 也会返回 "InfiniBand"，因为 RoCE 使用 IB 传输协议
        """
        if not self.ssh_manager:
            return False

        try:
            # 先读取 link_layer（关键判断依据）
            link_layer_cmd = f"cat /sys/class/infiniband/{device}/ports/1/link_layer 2>/dev/null"
            link_layer_result = self.ssh_manager.execute_on_host(host, link_layer_cmd, timeout=30)

            if link_layer_result.success and link_layer_result.stdout.strip():
                link_layer = link_layer_result.stdout.strip().lower()
                info.link_layer = link_layer

                # 根据 link_layer 判断设备类型
                if link_layer == "infiniband":
                    info.device_type = RDMADeviceType.INFINIBAND
                elif link_layer == "ethernet":
                    # Ethernet link_layer 表示 RoCE
                    info.device_type = RDMADeviceType.ROCE
                else:
                    info.device_type = RDMADeviceType.UNKNOWN

            # 读取 transport（补充信息）
            transport_cmd = f"cat /sys/class/infiniband/{device}/transport 2>/dev/null"
            transport_result = self.ssh_manager.execute_on_host(host, transport_cmd, timeout=30)

            if transport_result.success and transport_result.stdout.strip():
                info.transport = transport_result.stdout.strip().lower()

            # 读取更多设备信息
            self._read_sysfs_attrs(host, device, info)

            # 如果 link_layer 检测成功，返回 True
            if info.link_layer:
                return True

            return False

        except Exception as e:
            logger.error(f"[{host}] sysfs检测失败 {device}: {e}")
            return False

    def _read_sysfs_attrs(self, host: str, device: str, info: RDMADeviceInfo):
        """读取sysfs属性"""
        if not self.ssh_manager:
            return

        attrs = {
            "state": f"cat /sys/class/infiniband/{device}/ports/1/state 2>/dev/null",
            "physical_state": f"cat /sys/class/infiniband/{device}/ports/1/phys_state 2>/dev/null",
            "link_layer": f"cat /sys/class/infiniband/{device}/ports/1/link_layer 2>/dev/null",
            "rate": f"cat /sys/class/infiniband/{device}/ports/1/rate 2>/dev/null",
            "fw_ver": f"cat /sys/class/infiniband/{device}/fw_ver 2>/dev/null",
            "board_id": f"cat /sys/class/infiniband/{device}/board_id 2>/dev/null"
        }

        for attr, cmd in attrs.items():
            try:
                result = self.ssh_manager.execute_on_host(host, cmd, timeout=10)
                if result.success and result.stdout.strip():
                    setattr(info, attr, result.stdout.strip())
            except Exception:
                pass

    def _detect_via_ibv_devinfo(self, host: str, device: str, info: RDMADeviceInfo) -> bool:
        """通过ibv_devinfo检测设备类型"""
        if not self.ssh_manager:
            return False

        try:
            # 使用ibv_devinfo -v获取详细信息
            cmd = f"ibv_devinfo -v -d {device} 2>/dev/null"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if not result.success or not result.stdout.strip():
                return False

            output = result.stdout

            # 解析transport
            transport_match = re.search(r'transport:\s+(\S+)', output, re.IGNORECASE)
            if transport_match:
                transport = transport_match.group(1).lower()
                info.transport = transport

                if transport == "infiniband":
                    info.device_type = RDMADeviceType.INFINIBAND
                elif "roce" in transport:
                    info.device_type = RDMADeviceType.ROCE

            # 解析link_layer
            link_layer_match = re.search(r'link_layer:\s+(\S+)', output, re.IGNORECASE)
            if link_layer_match:
                info.link_layer = link_layer_match.group(1).lower()

                # 通过link_layer进一步确认
                if info.device_type == RDMADeviceType.UNKNOWN:
                    if info.link_layer == "infiniband":
                        info.device_type = RDMADeviceType.INFINIBAND
                    elif info.link_layer == "ethernet":
                        info.device_type = RDMADeviceType.ROCE

            # 解析状态
            state_match = re.search(r'state:\s+(\S+)', output, re.IGNORECASE)
            if state_match:
                info.state = state_match.group(1)

            phys_state_match = re.search(r'physical_state:\s+(\S+)', output, re.IGNORECASE)
            if phys_state_match:
                info.physical_state = phys_state_match.group(1)

            # 解析速率
            rate_match = re.search(r'active_speed:\s+(.+?)(?:\n|$)', output, re.IGNORECASE)
            if rate_match:
                info.rate = rate_match.group(1).strip()

            # 解析固件版本
            fw_match = re.search(r'fw_ver:\s+(\S+)', output, re.IGNORECASE)
            if fw_match:
                info.fw_ver = fw_match.group(1)

            return info.device_type != RDMADeviceType.UNKNOWN

        except Exception as e:
            logger.error(f"[{host}] ibv_devinfo检测失败 {device}: {e}")
            return False

    def _detect_via_rdma_link(self, host: str, device: str, info: RDMADeviceInfo) -> bool:
        """通过rdma link检测设备类型"""
        if not self.ssh_manager:
            return False

        try:
            # 使用rdma link show获取信息
            cmd = f"rdma link show {device}/1 2>/dev/null"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if not result.success or not result.stdout.strip():
                return False

            output = result.stdout

            # 解析netdev
            netdev_match = re.search(r'netdev\s+(\S+)', output)
            if netdev_match:
                info.netdev = netdev_match.group(1)

            # 解析状态
            state_match = re.search(r'state\s+(\S+)', output)
            if state_match:
                info.state = state_match.group(1)

            physical_state_match = re.search(r'physical_state\s+(\S+)', output)
            if physical_state_match:
                info.physical_state = physical_state_match.group(1)

            # 通过netdev进一步确认类型
            if info.netdev:
                # 检查是否有IB接口名
                if info.netdev.startswith('ib'):
                    info.device_type = RDMADeviceType.INFINIBAND
                else:
                    # 以太网接口，可能是RoCE
                    info.device_type = RDMADeviceType.ROCE

            return info.device_type != RDMADeviceType.UNKNOWN

        except Exception as e:
            logger.error(f"[{host}] rdma link检测失败 {device}: {e}")
            return False

    def get_all_devices(self, host: str) -> List[str]:
        """
        获取主机上所有RDMA设备

        Args:
            host: 主机名或IP

        Returns:
            RDMA设备名称列表
        """
        if not self.ssh_manager:
            return []

        try:
            # 方法1: 通过sysfs
            cmd = "ls /sys/class/infiniband/ 2>/dev/null"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                devices = [d.strip() for d in result.stdout.strip().split('\n') if d.strip()]
                if devices:
                    return devices

            # 方法2: 通过ibv_devices
            cmd = "ibv_devices 2>/dev/null | tail -n +2 | awk '{print $1}'"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                devices = [d.strip() for d in result.stdout.strip().split('\n') if d.strip()]
                return devices

            return []

        except Exception as e:
            logger.error(f"[{host}] 获取RDMA设备列表失败: {e}")
            return []

    # 一条命令读出全部 RDMA 设备全部端口的链路层/速率/状态（逐设备多次 SSH 太慢）。
    # 速率取法与 aicloud-platform 的 net_facts 一致：ibstat 为主源（直接给数字，含 Active 态语义），
    # 读不到再退回 sysfs 的 rate 文本。每行输出:
    #   设备名|端口|link_layer|端口状态|速率|速率来源(ibstat/sysfs)
    DEVICES_INFO_CMD = r'''
ibmap=$(ibstat 2>/dev/null | awk '
  function emit() { if (dev != "" && port != "") print dev "|" port "|" state "|" rate }
  /^CA[[:space:]]/ { emit(); dev = $2; q = sprintf("%c", 39); gsub(q, "", dev); port = ""; state = ""; rate = ""; next }
  /^[[:space:]]*Port [0-9]+:/ { emit(); port = $2; sub(/:$/, "", port); state = ""; rate = ""; next }
  /^[[:space:]]*State:/ { sub(/^[[:space:]]*State:[[:space:]]*/, ""); state = $0; next }
  /^[[:space:]]*Rate:/ { sub(/^[[:space:]]*Rate:[[:space:]]*/, ""); rate = $1; next }
  END { emit() }')
for d in /sys/class/infiniband/*; do
  [ -d "$d" ] || continue
  dev=$(basename "$d")
  for p in "$d"/ports/*; do
    [ -d "$p" ] || continue
    rate=""; src=ibstat
    line=$(printf '%s\n' "$ibmap" | awk -F'|' -v d="$dev" -v n="$(basename "$p")" '$1==d && $2==n {print; exit}')
    [ -n "$line" ] && rate=$(printf '%s' "$line" | cut -d'|' -f4)
    if [ -z "$rate" ]; then
      rate=$(cat "$p/rate" 2>/dev/null | tr '\n' ';'); src=sysfs
    fi
    echo "$dev|$(basename "$p")|$(cat "$p/link_layer" 2>/dev/null)|$(cat "$p/state" 2>/dev/null)|$rate|$src"
  done
done
'''

    @staticmethod
    def parse_rate_gbps(rate_text: str) -> Optional[float]:
        """把速率解析成线速(Gbps)，解析不了返回 None

        ibstat 给的是纯数字（"200"）。sysfs 的 rate 文本随内核格式而异:
            "200 Gb/sec (4X HDR)"                         旧内核
            "400 GbE (4X NDR)"                            新内核(RoCE)
            "200 Gbps (4X HDR)"                           新内核(IB)
            "Max: 400 GbE (4X NDR);Active: 200 GbE ..."   最新内核
        有 Max 行时取 Max：那是网卡自身能力，不随链路 up/down 变化
        """
        if not rate_text:
            return None
        text = rate_text.strip()
        if re.fullmatch(r"[\d.]+", text):
            return float(text)
        for pattern in (r"Max:\s*([\d.]+)\s*Gb", r"([\d.]+)\s*Gb"):
            match = re.search(pattern, text)
            if match:
                try:
                    return float(match.group(1))
                except ValueError:
                    return None
        return None

    def collect_devices_info(self, host: str) -> Dict[str, Tuple[str, str, str]]:
        """
        一次性读取主机上全部 RDMA 设备的 link_layer / 速率 / 端口状态

        多端口设备只保留一个端口：速率最高的 RoCE 口（没有 RoCE 口则保留第一个口）

        Args:
            host: 主机名或IP

        Returns:
            {设备名: (link_layer, 速率文本, 端口状态)}，命令失败返回空字典
        """
        if not self.ssh_manager:
            return {}

        try:
            result = self.ssh_manager.execute_on_host(host, self.DEVICES_INFO_CMD, timeout=30)
            if not result.success:
                return {}

            per_device: Dict[str, Tuple[str, str, str]] = {}
            for line in (result.stdout or "").splitlines():
                parts = (line.strip().split("|") + [""] * 6)[:6]
                dev, _port, link_layer, state, rate, _src = (p.strip() for p in parts)
                if not dev:
                    continue
                rate = rate.rstrip(";").strip()
                info = (link_layer, rate, state)
                current = per_device.get(dev)
                if current is None or self._port_rank(info) > self._port_rank(current):
                    per_device[dev] = info
            return per_device

        except Exception as e:
            logger.error(f"[{host}] 读取RDMA设备信息失败: {e}")
            return {}

    @classmethod
    def _port_rank(cls, info: Tuple[str, str, str]) -> Tuple[bool, float]:
        """端口排序依据：RoCE 口优先，其次速率高的优先"""
        link_layer, rate, _state = info
        return (link_layer.lower() == "ethernet", cls.parse_rate_gbps(rate) or 0.0)

    def select_roce_devices(self, host: str) -> Tuple[List[str], Dict[str, Any]]:
        """
        选取主机上速度最快的 RoCE 网卡，并统计各类 RoCE 网卡的数量

        节点上可能混有不同速率的 RoCE 网卡（如 8 张 400G 计算网卡 + 2 张 200G 存储网卡），
        带宽测试只能按一个理论带宽判定，所以只测最快的那一类。

        Args:
            host: 主机名或IP

        Returns:
            (选中的设备名列表, 统计报告)。报告字段:
                groups               按速率分组的 RoCE 网卡（速率降序）:
                                     [{rate_gbps, rate, count, devices}]
                selected / excluded  纳入测试 / 未纳入测试的设备
                fastest_rate_gbps    选中的速率
                dominant_rate_gbps / dominant_count   数量最多的一类及其数量
                fallback             非 None 表示无法按 RoCE 速率筛选，退回全部设备:
                                     no_roce=没有 RoCE 设备（如纯 IB 集群）
                                     no_rate=速率都读不到
        """
        all_devices = self.get_all_devices(host)
        report: Dict[str, Any] = {
            "total_rdma": len(all_devices),
            "groups": [],
            "selected": [],
            "excluded": [],
            "fastest_rate_gbps": None,
            "dominant_rate_gbps": None,
            "dominant_count": 0,
            "fallback": None,
        }
        if not all_devices:
            return [], report

        infos = self.collect_devices_info(host)
        # 设备名 -> (线速Gbps, rate原始文本, 端口状态)；link_layer 为 Ethernet 即 RoCE
        roce: Dict[str, Tuple[Optional[float], str, str]] = {}
        for dev in all_devices:
            link_layer, rate_text, state = infos.get(dev, ("", "", ""))
            if link_layer.lower() == "ethernet":
                roce[dev] = (self.parse_rate_gbps(rate_text), rate_text, state)

        groups: Dict[Optional[float], List[str]] = {}
        rate_text_of: Dict[Optional[float], str] = {}
        for dev, (rate_gbps, rate_text, state) in roce.items():
            groups.setdefault(rate_gbps, []).append(dev)
            rate_text_of.setdefault(rate_gbps, rate_text)

        known = [r for r in groups if r is not None]
        if not roce:
            # 没有 RoCE 设备（纯 IB 集群等）：保持原行为，所有设备都测
            selected = list(all_devices)
            report["fallback"] = "no_roce"
        elif not known:
            selected = [d for d in all_devices if d in roce]
            report["fallback"] = "no_rate"
        else:
            fastest = max(known)
            # 沿用 get_all_devices 的设备顺序，三轮配对靠同序号设备对应
            selected = [d for d in all_devices if d in groups[fastest]]
            report["fastest_rate_gbps"] = fastest

        report["groups"] = [
            {"rate_gbps": r, "rate": rate_text_of[r], "count": len(groups[r]),
             "devices": list(groups[r])}
            for r in sorted(groups, key=lambda r: (r is None, -(r or 0.0)))
        ]
        selected_set = set(selected)
        report["selected"] = selected
        report["excluded"] = [
            {"device": d, "rate_gbps": rate, "rate": text, "state": state}
            for d, (rate, text, state) in roce.items()
            if d not in selected_set
        ]
        if groups:
            # 数量最多的一类；数量相同时取速率高的
            dominant = max(groups, key=lambda r: (len(groups[r]), r or 0.0))
            report["dominant_rate_gbps"] = dominant
            report["dominant_count"] = len(groups[dominant])
        return selected, report

    @staticmethod
    def format_roce_summary(report: Dict[str, Any]) -> str:
        """把 select_roce_devices 的统计报告压成一行日志"""
        def label(group: Dict[str, Any]) -> str:
            # 只留 "200 Gb/sec" / "400 GbE" 这一段，去掉括号里的编码说明
            text = (group.get("rate") or "").split(";")[0]
            text = re.sub(r"\s*\(.*?\)", "", text).strip()
            if re.fullmatch(r"[\d.]+", text):
                text += " Gbps"   # ibstat 给的是纯数字
            return text or "未知速率"

        groups = report.get("groups", [])
        if not groups:
            if report.get("fallback") == "no_roce":
                return f"未发现 RoCE 设备（共 {report['total_rdma']} 个 RDMA 设备），全部纳入测试"
            return "未发现 RDMA 设备"

        parts = [f"{label(g)} × {g['count']}" for g in groups]
        dominant_rate = report.get("dominant_rate_gbps")
        dominant = next((g for g in groups if g.get("rate_gbps") == dominant_rate), groups[0])
        msg = (f"RoCE 网卡统计: {', '.join(parts)}；"
               f"数量最多的一类: {label(dominant)} × {report['dominant_count']}")

        if report.get("fallback") == "no_rate":
            msg += "；速率读取失败，全部纳入测试"
        else:
            msg += f"；本次只测最快的 {label(groups[0])} 共 {len(report['selected'])} 块"
            excluded = [e["device"] for e in report.get("excluded", [])]
            if excluded:
                msg += f"（未纳入: {', '.join(excluded)}）"
        return msg

    def detect_all_devices(self, host: str) -> List[RDMADeviceInfo]:
        """
        检测主机上所有RDMA设备

        Args:
            host: 主机名或IP

        Returns:
            RDMADeviceInfo列表
        """
        devices = self.get_all_devices(host)
        results = []

        for device in devices:
            info = self.detect_device_type(host, device)
            results.append(info)

        return results

    def get_device_netdev(self, host: str, device: str) -> Optional[str]:
        """
        获取RDMA设备对应的网络接口

        Args:
            host: 主机名或IP
            device: RDMA设备名称

        Returns:
            网络接口名称
        """
        if not self.ssh_manager:
            return None

        try:
            # 方法1: 通过ibdev2netdev
            cmd = f"ibdev2netdev 2>/dev/null | grep {device}"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                # 解析: mlx5_0 port 1 ==> ib0
                match = re.search(r'=>\s+(\S+)', result.stdout)
                if match:
                    return match.group(1)

            # 方法2: 通过rdma link
            cmd = f"rdma link show {device}/1 2>/dev/null"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                match = re.search(r'netdev\s+(\S+)', result.stdout)
                if match:
                    return match.group(1)

            return None

        except Exception as e:
            logger.error(f"[{host}] 获取RDMA设备网络接口失败 {device}: {e}")
            return None

    def is_device_ready(self, host: str, device: str) -> bool:
        """
        检查RDMA设备是否就绪

        Args:
            host: 主机名或IP
            device: RDMA设备名称

        Returns:
            设备是否就绪
        """
        info = self.detect_device_type(host, device)

        # 检查状态
        if info.state.lower() in ['active', 'ib:active', '4']:
            return True

        if 'active' in info.state.lower():
            return True

        return False

    def get_device_by_netdev(self, host: str, netdev: str) -> Optional[str]:
        """
        根据网络接口名获取对应的RDMA设备

        Args:
            host: 主机名或IP
            netdev: 网络接口名称

        Returns:
            RDMA设备名称
        """
        if not self.ssh_manager:
            return None

        try:
            # 方法1: 通过ibdev2netdev
            cmd = f"ibdev2netdev 2>/dev/null | grep {netdev}"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                # 解析: mlx5_0 port 1 ==> ib0
                match = re.search(r'^(\S+)\s+port', result.stdout)
                if match:
                    return match.group(1)

            # 方法2: 通过rdma link
            cmd = f"rdma link show 2>/dev/null | grep 'netdev {netdev}'"
            result = self.ssh_manager.execute_on_host(host, cmd, timeout=30)

            if result.success and result.stdout.strip():
                match = re.search(r'link\s+(\S+)/', result.stdout)
                if match:
                    return match.group(1)

            return None

        except Exception as e:
            logger.error(f"[{host}] 获取RDMA设备失败 {netdev}: {e}")
            return None
