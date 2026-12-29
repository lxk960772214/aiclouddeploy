"""
集群模型
"""

from dataclasses import dataclass, field
from typing import List, Optional, Dict, Any
from enum import Enum

# 用相对导入：本包既会以 src.models 出现，也会在步骤/网络模块里被当成顶层包 models 导入
from .device_check import DeviceCheckConfig


class NodeRole(Enum):
    """节点角色"""
    NFS_SERVER = "nfs_server"
    TIME_SERVER = "time_server"
    GPU_NODE = "gpu_node"
    CPU_NODE = "cpu_node"


class StorageType(Enum):
    """存储类型"""
    SINGLE = "single"
    RAID0 = "raid0"
    RAID1 = "raid1"
    RAID5 = "raid5"
    RAID10 = "raid10"


@dataclass
class NodeAuthConfig:
    """节点认证配置"""
    auth_type: str = "key"  # key | password
    username: str = "ubuntu"
    private_key: Optional[str] = None
    password: Optional[str] = None

    def to_dict(self) -> Dict:
        return {
            "auth_type": self.auth_type,
            "username": self.username,
            "private_key": "***" if self.private_key else None,
            "password": "***" if self.password else None
        }


@dataclass
class JumphostConfig:
    """跳转服务器配置"""
    host: str
    port: int = 22
    auth_type: str = "key"
    username: str = "ubuntu"
    private_key: Optional[str] = None
    password: Optional[str] = None
    node_auth: Optional[NodeAuthConfig] = None  # 用于访问节点的认证配置

    def to_dict(self) -> Dict:
        return {
            "host": self.host,
            "port": self.port,
            "auth_type": self.auth_type,
            "username": self.username,
            "private_key": "***" if self.private_key else None,
            "password": "***" if self.password else None,
            "node_auth": self.node_auth.to_dict() if self.node_auth else None
        }


@dataclass
class StorageConfig:
    """存储配置"""
    type: StorageType = StorageType.SINGLE
    device: Optional[str] = None
    devices: List[str] = field(default_factory=list)
    mount_point: str = "/ssd"
    filesystem: str = "ext4"
    format_disk: bool = False  # 是否格式化磁盘（默认不格式化，防止数据丢失）

    # 各类型的最少设备数，以及 RAID 类型对应的 mdadm 级别。新增 RAID 级别时
    # StorageType 和这两张表都要加（tests/test_batch_config.py 核对三者一致）；
    # 步骤 06 的挂载、已配置检查、后置检查都从 raid_level 取级别
    MIN_DEVICES = {"single": 1, "raid0": 2, "raid1": 2, "raid5": 3, "raid10": 4}
    RAID_LEVELS = {"raid0": 0, "raid1": 1, "raid5": 5, "raid10": 10}
    # 支持的文件系统，以及各自 mkfs 的强制覆盖开关：mkfs.ext4 是 -F（大写），mkfs.xfs 是 -f
    # （小写）。写成不一样会在节点上报 invalid option；写了别的文件系统在加载配置时报错
    MKFS_FORCE_FLAGS = {"ext4": "-F", "xfs": "-f"}

    @property
    def type_name(self) -> str:
        """存储类型的字符串形式（从 YAML 加载时是字符串，手工构造时可能是 StorageType）"""
        return self.type.value if isinstance(self.type, StorageType) else self.type

    @property
    def raid_level(self) -> Optional[int]:
        """RAID 类型对应的 mdadm 级别；单盘或不认识的类型返回 None"""
        return self.RAID_LEVELS.get(self.type_name)

    def _validate(self):
        """验证存储配置（ConfigLoader.validate 调用）

        type 从 YAML 加载时是字符串，手工构造时可能是 StorageType，两种都要认。
        曾经只和 StorageType 枚举比较，对真实配置恒不命中，等于没有校验。
        """
        storage_type = self.type_name
        min_devices = self.MIN_DEVICES.get(storage_type)
        if min_devices is None:
            raise ValueError(f"未知的存储类型: {storage_type}（可选 {' / '.join(self.MIN_DEVICES)}）")
        device_count = len(self.devices) if self.devices else (1 if self.device else 0)
        if device_count < min_devices:
            if storage_type == "single":
                raise ValueError("single 模式需要指定 device 或 devices")
            raise ValueError(
                f"{storage_type} 模式需要至少 {min_devices} 个设备，当前只有 {device_count} 个")
        if self.filesystem not in self.MKFS_FORCE_FLAGS:
            raise ValueError(f"不支持的 filesystem: {self.filesystem}（可选 {' / '.join(self.MKFS_FORCE_FLAGS)}）")

    def to_dict(self) -> Dict:
        return {
            "type": self.type_name,
            "device": self.device,
            "devices": self.devices,
            "mount_point": self.mount_point,
            "filesystem": self.filesystem,
            "format_disk": self.format_disk
        }


@dataclass
class NodeConfig:
    """节点配置"""
    hostname: str
    ip: str
    roles: List[str] = field(default_factory=list)
    storage: Optional[StorageConfig] = None
    port: int = 22  # SSH端口
    username: Optional[str] = None  # SSH用户名
    password: Optional[str] = None  # SSH密码
    private_key: Optional[str] = None  # SSH私钥路径

    @property
    def is_nfs_server(self) -> bool:
        return NodeRole.NFS_SERVER.value in self.roles

    @property
    def is_time_server(self) -> bool:
        return NodeRole.TIME_SERVER.value in self.roles

    @property
    def is_gpu_node(self) -> bool:
        return NodeRole.GPU_NODE.value in self.roles

    def to_dict(self) -> Dict:
        return {
            "hostname": self.hostname,
            "ip": self.ip,
            "port": self.port,
            "roles": self.roles,
            "storage": self.storage.to_dict() if self.storage else None
        }


@dataclass
class NFSConfig:
    """NFS配置"""
    enabled: bool = True
    action: str = "share"  # share: 共享(挂载) | unshare: 取消共享(卸载)
    server: Optional[str] = None
    export_path: str = "/ssd/nfs"
    client_mount: str = "/data"
    client_ips: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict:
        return {
            "enabled": self.enabled,
            "action": self.action,
            "server": self.server,
            "export_path": self.export_path,
            "client_mount": self.client_mount,
            "client_ips": self.client_ips
        }


@dataclass
class TimeSyncConfig:
    """时间同步与DNS配置"""
    server: Optional[str] = None
    timezone: str = "Asia/Shanghai"
    dns_servers: str = "223.5.5.5"  # DNS服务器，多个用空格分隔（如 "223.5.5.5 8.8.8.8"）

    def to_dict(self) -> Dict:
        return {
            "server": self.server,
            "timezone": self.timezone,
            "dns_servers": self.dns_servers
        }


@dataclass
class NodeProxyConfig:
    """节点侧联网代理配置（最简版：跳板机上跑一个 http 代理，节点 apt/在线下载走它）

    只覆盖"节点自己发起"的联网：
    - apt：step_0g 写 /etc/apt/apt.conf.d/95proxy
    - 节点上 smart_download 的 wget/curl：注入 http_proxy/https_proxy 环境变量
    大文件（CUDA/驱动/OFED）由控制机下载分发，不走这里的代理。
    不配置该段 = 节点直连，工具行为与原来完全一致。

    address 用 http:// 代理即可（https 请求经 CONNECT 隧道走同一个代理）。
    """
    address: str = ""       # 如 http://10.100.9.254:3128（跳板机内网IP）
    no_proxy: str = "localhost,127.0.0.1,10.100.0.0/16,.svc,.cluster.local"

    @property
    def enabled(self) -> bool:
        return bool(self.address)

    def to_dict(self) -> Dict:
        return {
            "address": self.address,
            "no_proxy": self.no_proxy,
        }


@dataclass
class NetworkTypeConfig:
    """单个网络类型配置"""
    description: str = ""
    interfaces: List[str] = field(default_factory=list)
    rdma_devices: List[str] = field(default_factory=list)
    enabled: bool = True
    skip_performance_test: bool = False
    skip_inter_host_test: bool = False
    theoretical_bandwidth_gbps: float = 100.0

    def to_dict(self) -> Dict:
        return {
            "description": self.description,
            "interfaces": self.interfaces,
            "rdma_devices": self.rdma_devices,
            "enabled": self.enabled,
            "skip_performance_test": self.skip_performance_test,
            "skip_inter_host_test": self.skip_inter_host_test,
            "theoretical_bandwidth_gbps": self.theoretical_bandwidth_gbps
        }


@dataclass
class IBWriteBWConfig:
    """ib_write_bw测试参数"""
    duration: int = 10
    size: int = 65536
    port_base: int = 18500
    min_bandwidth_percent: float = 90.0

    def to_dict(self) -> Dict:
        return {
            "duration": self.duration,
            "size": self.size,
            "port_base": self.port_base,
            "min_bandwidth_percent": self.min_bandwidth_percent
        }


@dataclass
class SSHKeyConfig:
    """SSH免密登录配置"""
    enabled: bool = True  # 是否启用免密配置
    users: Optional[List[str]] = None  # 要配置免密的用户列表，None表示自动检测部署用户
    # 密钥配置（可选，不指定则自动生成）
    private_key: Optional[str] = None  # 指定私钥路径
    public_key: Optional[str] = None  # 指定公钥路径或公钥内容

    def to_dict(self) -> Dict:
        return {
            "enabled": self.enabled,
            "users": self.users,
            "private_key": "***" if self.private_key else None,
            "public_key": "***" if self.public_key else None
        }


@dataclass
class NetworkConfig:
    """网络配置

    两种写法，都只被 step 34（NFS 走存储网）、step 45（计算网网卡）和 IPResolver 消费：
    1. 新格式: management/compute/storage 各一段（NetworkTypeConfig）
    2. 旧格式: compute_nics/storage_nics/management_nics 列表
    """
    # 新格式 - 独立网络类型配置
    management: Optional[NetworkTypeConfig] = None
    compute: Optional[NetworkTypeConfig] = None
    storage: Optional[NetworkTypeConfig] = None
    ib_write_bw: Optional[IBWriteBWConfig] = None

    # 旧格式 - 保留向后兼容
    compute_nics: List[str] = field(default_factory=list)
    storage_nics: List[str] = field(default_factory=list)
    management_nics: List[str] = field(default_factory=list)

    # step 00 设备一致性检查（cluster.yaml 的 network.device_consistency_check），不配则用内置默认值
    device_consistency_check: Optional[DeviceCheckConfig] = None

    def get_network_interfaces(self, network_type: str) -> List[str]:
        """获取指定网络类型的接口列表"""
        network = getattr(self, network_type, None)
        if network and isinstance(network, NetworkTypeConfig):
            return network.interfaces
        # 回退到旧格式
        if network_type == 'management':
            return self.management_nics
        elif network_type == 'compute':
            return self.compute_nics
        elif network_type == 'storage':
            return self.storage_nics
        return []

    def has_network_config(self, network_type: str) -> bool:
        """检查是否配置了指定网络类型"""
        network = getattr(self, network_type, None)
        if network and isinstance(network, NetworkTypeConfig) and network.enabled:
            return bool(network.interfaces or network.rdma_devices)
        # 检查旧格式
        if network_type == 'management':
            return bool(self.management_nics)
        elif network_type == 'compute':
            return bool(self.compute_nics)
        elif network_type == 'storage':
            return bool(self.storage_nics)
        return False

    def to_dict(self) -> Dict:
        result = {
            # 新格式
            "management": self.management.to_dict() if self.management else None,
            "compute": self.compute.to_dict() if self.compute else None,
            "storage": self.storage.to_dict() if self.storage else None,
            "ib_write_bw": self.ib_write_bw.to_dict() if self.ib_write_bw else None,
            # 旧格式
            "compute_nics": self.compute_nics,
            "storage_nics": self.storage_nics,
            "management_nics": self.management_nics,
            "device_consistency_check": self.device_consistency_check.to_dict() if self.device_consistency_check else None,
        }
        return result


@dataclass
class NodeBatchConfig:
    """批量节点配置"""
    enabled: bool = False
    hosts_file: Optional[str] = None  # hosts格式文件路径
    hosts_content: Optional[str] = None  # hosts格式内容
    base_hostname_prefix: str = "node"  # 基础主机名前缀
    base_ip_prefix: str = "10.0.0"  # 基础IP前缀
    count: int = 0  # 批量节点数量
    start_index: int = 1  # 起始索引
    roles: List[str] = field(default_factory=list)  # 批量节点默认角色
    storage_template: Optional[StorageConfig] = None  # 存储配置模板
    auth_template: Optional[NodeAuthConfig] = None  # 认证配置模板

    def to_dict(self) -> Dict:
        return {
            "enabled": self.enabled,
            "hosts_file": self.hosts_file,
            "hosts_content": self.hosts_content,
            "base_hostname_prefix": self.base_hostname_prefix,
            "base_ip_prefix": self.base_ip_prefix,
            "count": self.count,
            "start_index": self.start_index,
            "roles": self.roles,
            "storage_template": self.storage_template.to_dict() if self.storage_template else None,
            "auth_template": self.auth_template.to_dict() if self.auth_template else None
        }


@dataclass
class DeploymentConfig:
    """部署执行配置"""
    parallel: bool = True
    max_workers: int = 2
    timeout: int = 300
    retry: int = 0
    continue_on_failure: bool = False


@dataclass
class ClusterConfig:
    """集群配置"""
    name: str = "gpu-cluster"
    description: str = ""
    deploy_user: Optional[str] = None  # 部署用户（可选，默认使用登录用户）
    create_users: bool = False  # 是否创建ubuntu用户（默认不创建）
    jumphost: Optional[JumphostConfig] = None
    nodes: List[NodeConfig] = field(default_factory=list)
    node_batch: NodeBatchConfig = field(default_factory=NodeBatchConfig)  # 批量节点配置
    nfs: NFSConfig = field(default_factory=NFSConfig)
    time_sync: TimeSyncConfig = field(default_factory=TimeSyncConfig)
    node_proxy: NodeProxyConfig = field(default_factory=NodeProxyConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    ssh_key: Optional["SSHKeyConfig"] = None  # SSH免密登录配置
    deployment: DeploymentConfig = field(default_factory=DeploymentConfig)

    @property
    def node_count(self) -> int:
        return len(self.nodes)

    @property
    def nfs_server_node(self) -> Optional[NodeConfig]:
        for node in self.nodes:
            if node.is_nfs_server:
                return node
        return None

    @property
    def time_server_node(self) -> Optional[NodeConfig]:
        for node in self.nodes:
            if node.is_time_server:
                return node
        return None

    @property
    def gpu_nodes(self) -> List[NodeConfig]:
        return [node for node in self.nodes if node.is_gpu_node]

    @property
    def client_nodes(self) -> List[NodeConfig]:
        """非NFS服务器的节点"""
        return [node for node in self.nodes if not node.is_nfs_server]

    def get_node_by_hostname(self, hostname: str) -> Optional[NodeConfig]:
        for node in self.nodes:
            if node.hostname == hostname:
                return node
        return None

    def get_node_by_ip(self, ip: str) -> Optional[NodeConfig]:
        for node in self.nodes:
            if node.ip == ip:
                return node
        return None

    def get_all_ips(self) -> List[str]:
        return [node.ip for node in self.nodes]

    def get_all_hostnames(self) -> List[str]:
        return [node.hostname for node in self.nodes]

    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "description": self.description,
            "deploy_user": self.deploy_user,
            "create_users": self.create_users,
            "jumphost": self.jumphost.to_dict() if self.jumphost else None,
            "nodes": [node.to_dict() for node in self.nodes],
            "node_batch": self.node_batch.to_dict(),
            "nfs": self.nfs.to_dict(),
            "time_sync": self.time_sync.to_dict(),
            "network": self.network.to_dict(),
            "ssh_key": self.ssh_key.to_dict() if self.ssh_key else None,
            "node_count": self.node_count
        }
