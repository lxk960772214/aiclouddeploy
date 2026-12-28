"""
配置加载器 - YAML配置解析和验证
"""

import os
import yaml
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, field
from pathlib import Path
import re

# 从 models.cluster 导入模型类
from src.models.cluster import (
    NodeAuthConfig,
    JumphostConfig,
    StorageConfig,
    NodeConfig,
    NFSConfig,
    TimeSyncConfig,
    NodeProxyConfig,
    NetworkConfig,
    NetworkTypeConfig,
    IBWriteBWConfig,
    NodeBatchConfig,
    ClusterConfig,
    DeploymentConfig,
    SSHKeyConfig,
)
from src.models.device_check import DeviceCheckConfig
from src.utils.kdump_spec import normalize_crashkernel
from src.report.customer import AUDIENCES as REPORT_AUDIENCES


@dataclass
class KernelConfig:
    """内核配置"""
    mode: str = "keep"  # keep | specify
    keep: Dict[str, Any] = field(default_factory=lambda: {"lock_version": True, "update_grub": True})
    specify: Dict[str, Any] = field(default_factory=lambda: {"version": None})

    def __post_init__(self):
        self._validate()

    def _validate(self):
        if self.mode not in ["keep", "specify"]:
            raise ValueError(f"内核模式必须是 keep 或 specify, 当前: {self.mode}")
        if self.mode == "specify" and not self.specify.get("version"):
            raise ValueError("specify模式需要指定version")


@dataclass
class CudaConfig:
    """CUDA配置"""
    mode: str = "install"  # keep | install  keep=保持现有版本不安装, install=安装指定版本
    version: str = "12.8"
    toolkit_file: Optional[str] = None
    download_url: Optional[str] = None
    local_file: Optional[str] = None
    checksum: Optional[str] = None  # 校验和 (格式: sha256:xxx 或 md5:xxx)
    file_size: Optional[int] = None  # 文件大小(字节)


@dataclass
class NvidiaDriverConfig:
    """NVIDIA驱动配置"""
    mode: str = "install"  # keep | install  keep=保持现有版本不安装, install=安装指定版本
    version: str = "590.48.01"
    file: Optional[str] = None
    download_url: Optional[str] = None
    local_file: Optional[str] = None
    fabricmanager_local_file: Optional[str] = None  # fabricmanager本地deb路径，留空则走在线下载
    checksum: Optional[str] = None  # 校验和 (格式: sha256:xxx 或 md5:xxx)
    file_size: Optional[int] = None  # 文件大小(字节)


@dataclass
class MlnxOfedConfig:
    """MLNX_OFED配置"""
    enabled: bool = False  # 是否启用MLNX_OFED安装
    mode: str = "keep"  # keep | install  keep=保持现有版本不安装, install=安装指定版本
    version: str = "24.10-2.1.8.0"
    file: Optional[str] = None
    download_url: Optional[str] = None
    local_file: Optional[str] = None
    checksum: Optional[str] = None  # 校验和 (格式: sha256:xxx 或 md5:xxx)
    file_size: Optional[int] = None  # 文件大小(字节)


@dataclass
class OpenSSHConfig:
    """OpenSSH配置"""
    min_version: str = "1:8.9p1-3ubuntu0.10"
    auto_upgrade: bool = True


@dataclass
class AptMirrorConfig:
    """APT镜像源配置"""
    enabled: bool = False  # 是否启用换源
    mirror: str = "tuna"  # 镜像源: tuna, aliyun, ustc, 或自定义URL
    # 预定义镜像源URL模板
    MIRRORS = {
        "tuna": "https://mirrors.tuna.tsinghua.edu.cn/ubuntu/",
        "aliyun": "https://mirrors.aliyun.com/ubuntu/",
        "ustc": "https://mirrors.ustc.edu.cn/ubuntu/",
    }


@dataclass
class NCCLConfig:
    """NCCL配置"""
    enabled: bool = False
    install_method: str = "source"  # source | package | local_file
    install_path: str = "/home/ubuntu/nccl"
    download_url: Optional[str] = None  # 下载URL
    compile_jobs: Optional[int] = None  # 编译并行进程数，None表示使用nproc自动检测


@dataclass
class TestPackagesConfig:
    """性能测试软件包配置"""
    packages_dir: str = "packages"  # 工具包目录
    cublas_bench: Optional[str] = None  # 按 CUDA 12 编译的 CUBLAS 测试程序（cublasMatmulBench_cu12）
    # 按 CUDA 13 编译的同一个程序（cublasMatmulBench_cu13）；步骤 40 按节点上的 CUDA 版本选用
    cublas_bench_cuda13: Optional[str] = None
    # 正式计时前每个精度先预热多少次。新旧两个程序不同：新的（-W 参数）默认会预热 100 次，FP64 一次要半秒左右
    cublas_warmup: int = 20
    # cublasMatmulBench 是按 CUDA 12 编译的；节点上只装了 CUDA 13 时缺 libcublasLt.so.12 等库，
    # 用这个压缩包里的 CUDA 12 运行库补上（放到节点的 toolkit_dir/cuda12_compat，运行时加进 LD_LIBRARY_PATH）
    cublas_cuda12_compat: Optional[str] = None
    gpu_burn: Optional[str] = None  # GPU Burn测试工具包
    nccl: Optional[str] = None  # NCCL源码包（编译NCCL库用）
    nccl_tests: Optional[str] = None  # NCCL-tests测试工具包
    openmpi: Optional[str] = None  # OpenMPI包（多机测试）
    stream: str = "STREAM-master.zip"  # STREAM 源码包（内存带宽测试，step 46）
    work_dir: Optional[str] = None  # 测试工作目录（节点侧），供下方目录以 ${work_dir} 引用
    build_dir: str = "/tmp/gpu-test-build"  # 本地编译目录
    toolkit_dir: str = "/opt/gpu-test/toolkit"  # 共享工具目录
    result_dir: str = "/opt/gpu-test/result"  # 测试结果目录
    log_dir: str = "/opt/gpu-test/logs"  # 编译日志目录
    gpuburn_duration: int = 600  # GPU Burn测试时长(秒)
    gpuburn_compile_strategy: Optional[str] = None  # GPU Burn专属编译策略，None=跟随全局compile_strategy
    nccl_test_size: str = "8G"  # NCCL测试数据大小
    compile_jobs: Optional[int] = None  # 编译并行进程数，None表示自动(nproc)
    compile_strategy: str = "single_node"  # 编译策略: local, single_node, role_based
    compile_role: str = "test_compile"  # 编译角色名称（role_based模式）
    # ---- 各项测试的参数（口径沿用 aicloud-platform 的同名测试，None 表示用步骤里的默认值）----
    # STREAM（step 46）：数组元素个数必须远大于 CPU 三级缓存，否则结果虚高
    stream_array_size: int = 100000000
    stream_channels: Optional[int] = None  # 手动指定有效内存通道数（dmidecode 读不到时用）
    stream_mtps: Optional[int] = None  # 手动指定内存运行频率（MT/s）
    stream_triad_gbs_min: Optional[float] = None  # Triad 验收值（GB/s）；不填则按理论带宽利用率判定
    # cuBLAS（step 40）：各精度的迭代次数。DDD / SSS 收敛慢，用小迭代数；其余用 200
    cublas_t: int = 200
    cublas_t_ddd: int = 5
    cublas_t_sss: int = 10
    # NCCL（step 41 单机 / step 45 多节点）：要测的原语，None = 步骤的默认清单
    nccl_test_items: Optional[List[str]] = None
    nccl_test_algos: Optional[List[str]] = None  # step 41 每个原语按哪些算法各跑一遍，None = 只用默认算法
    nccl_multi_test_items: Optional[List[str]] = None
    # GPU Burn（step 44）：要跑的档位（dp / sp / tc），None = 只跑 tc
    gpuburn_modes: Optional[List[str]] = None
    gpuburn_temp_warn_c: float = 88  # 最高温度超过它给出散热提示
    gpuburn_temp_max_c: float = 90  # 最高温度达到或超过它判失败
    # sysbench（step 43）：每个线程档位的运行秒数
    sysbench_time: int = 30
    # 性能测试报告（step 47）的口径：internal = 内部口径，对照理论值和验收线（默认）；
    # customer = 客户口径，结论由实测值与参照数据的差距得出，报告里不出现理论值和验收线（见 src/report/customer.py）。
    # 命令行 --report-audience 优先于这里
    report_audience: str = "internal"
    # 客户口径用的参照数据：以前一次测试留下的数据（采集目录或 bundle_*.tar.gz），每一项取其中各节点的最佳值，
    # 可以写多份（例如两台节点各自的采集包）。不写时用工具里记录的 A100 参照数据（customer.RECORDED_BASELINES），
    # 所以只测一台节点也能出客户报告。
    # 相对路径基于项目根目录；命令行 --report-baseline 优先于这里
    report_baseline: Optional[List[str]] = None


@dataclass
class KdumpConfig:
    """Kdump 崩溃转储配置（step 35）"""
    enabled: bool = True
    # 给抓取内核预留的内存（512M、2G……）；None = 按物理内存分档（见 utils/kdump_spec.py）
    crashkernel: Optional[str] = None
    crash_dir: str = "/var/crash"      # vmcore 在节点上的存放目录

    def __post_init__(self):
        self._validate()

    def _validate(self):
        # 这个值要原样写进节点上的配置文件和 GRUB：写法不对，要么在节点上才失败，要么被 shell 解释成别的东西
        crash_dir = self.crash_dir if isinstance(self.crash_dir, str) else ""
        if not crash_dir.startswith("/") or not re.fullmatch(r"[A-Za-z0-9._/+-]+", crash_dir):
            raise ValueError(
                f"kdump.crash_dir 必须是节点上的绝对路径，只能包含字母、数字和 . _ / + -，当前: {self.crash_dir!r}")
        self.enabled = bool(self.enabled)
        self.crashkernel = normalize_crashkernel(self.crashkernel)


@dataclass
class VersionsConfig:
    """软件版本配置"""
    cuda: CudaConfig = field(default_factory=CudaConfig)
    nvidia_driver: NvidiaDriverConfig = field(default_factory=NvidiaDriverConfig)
    mlnx_ofed: MlnxOfedConfig = field(default_factory=MlnxOfedConfig)
    kernel: KernelConfig = field(default_factory=KernelConfig)
    kdump: KdumpConfig = field(default_factory=KdumpConfig)
    openssh: OpenSSHConfig = field(default_factory=OpenSSHConfig)
    apt_mirror: AptMirrorConfig = field(default_factory=AptMirrorConfig)
    nccl: NCCLConfig = field(default_factory=NCCLConfig)
    test_packages: TestPackagesConfig = field(default_factory=TestPackagesConfig)


class ConfigLoader:
    """配置加载器"""

    def __init__(self, config_dir: str = "config"):
        self.config_dir = Path(config_dir)
        self.cluster_config: Optional[ClusterConfig] = None
        self.versions_config: Optional[VersionsConfig] = None

    def load_cluster_config(self, filename: str = "cluster.yaml") -> ClusterConfig:
        """加载集群配置"""
        config_path = self.config_dir / filename

        if not config_path.exists():
            raise FileNotFoundError(f"配置文件不存在: {config_path}")

        with open(config_path, 'r', encoding='utf-8') as f:
            raw_config = yaml.safe_load(f)

        self.cluster_config = self._parse_cluster_config(raw_config)
        return self.cluster_config

    def load_versions_config(self, filename: str = "versions.yaml") -> VersionsConfig:
        """加载版本配置"""
        config_path = self.config_dir / filename

        if not config_path.exists():
            raise FileNotFoundError(f"配置文件不存在: {config_path}")

        with open(config_path, 'r', encoding='utf-8') as f:
            raw_config = yaml.safe_load(f)

        self.versions_config = self._parse_versions_config(raw_config)
        return self.versions_config

    def _parse_cluster_config(self, raw: Dict) -> ClusterConfig:
        """解析集群配置"""
        cluster_raw = raw.get("cluster", {})

        # 解析跳转服务器
        jumphost_raw = raw.get("jumphost", {})
        jumphost = None
        if jumphost_raw:
            auth_raw = jumphost_raw.get("auth", {})

            # 支持两种配置格式：
            # 1. 嵌套格式: jumphost.auth.username/password
            # 2. 扁平格式: jumphost.username/password (向后兼容)
            auth_type = auth_raw.get("type") if auth_raw else jumphost_raw.get("auth_type", "key")
            username = auth_raw.get("username") if auth_raw else None
            if not username:
                username = jumphost_raw.get("username", "ubuntu")
            private_key = auth_raw.get("private_key") if auth_raw else None
            if not private_key:
                private_key = jumphost_raw.get("private_key")
            password = auth_raw.get("password") if auth_raw else None
            if not password:
                password = jumphost_raw.get("password")

            # 解析节点认证配置
            node_auth_raw = jumphost_raw.get("node_auth", {}) or (auth_raw.get("node_auth", {}) if auth_raw else {})
            node_auth = None
            if node_auth_raw:
                node_auth = NodeAuthConfig(
                    auth_type=node_auth_raw.get("type", "key"),
                    username=node_auth_raw.get("username", "ubuntu"),
                    private_key=node_auth_raw.get("private_key"),
                    password=node_auth_raw.get("password")
                )

            jumphost = JumphostConfig(
                host=jumphost_raw.get("host", ""),
                port=jumphost_raw.get("port", 22),
                auth_type=auth_type,
                username=username,
                private_key=private_key,
                password=password,
                node_auth=node_auth
            )

        # 解析节点列表
        nodes = []
        for node_raw in raw.get("nodes", []):
            storage_raw = node_raw.get("storage", {})
            storage = None
            if storage_raw:
                storage = StorageConfig(
                    type=storage_raw.get("type", "single"),
                    device=storage_raw.get("device"),
                    devices=storage_raw.get("devices", []),
                    mount_point=storage_raw.get("mount_point", "/ssd"),
                    filesystem=storage_raw.get("filesystem", "ext4"),
                    format_disk=storage_raw.get("format_disk", False)
                )
            nodes.append(NodeConfig(
                hostname=node_raw.get("hostname", ""),
                ip=node_raw.get("ip", ""),
                port=node_raw.get("port", 22),
                roles=node_raw.get("roles", []),
                storage=storage,
                username=node_raw.get("username"),
                password=node_raw.get("password"),
                private_key=node_raw.get("private_key")
            ))

        # 解析批量节点配置
        node_batch_raw = raw.get("node_batch", {})

        # 解析存储模板（兼容 storage 和 storage_template 两种写法）
        storage_template_raw = node_batch_raw.get("storage_template") or node_batch_raw.get("storage") or {}
        storage_template = None
        if storage_template_raw:
            storage_template = StorageConfig(
                type=storage_template_raw.get("type", "single"),
                device=storage_template_raw.get("device"),
                devices=storage_template_raw.get("devices", []),
                mount_point=storage_template_raw.get("mount_point", "/ssd"),
                filesystem=storage_template_raw.get("filesystem", "ext4"),
                # 默认不格式化，与 nodes[].storage 和 StorageConfig 的默认值一致。
                # 这里曾默认 True：批量配置漏写 format_disk 就等于同意清盘
                format_disk=storage_template_raw.get("format_disk", False)
            )

        # 解析认证模板
        auth_template_raw = node_batch_raw.get("auth_template", {})
        auth_template = None
        if auth_template_raw:
            auth_template = NodeAuthConfig(
                auth_type=auth_template_raw.get("type", "key"),
                username=auth_template_raw.get("username", "ubuntu"),
                private_key=auth_template_raw.get("private_key"),
                password=auth_template_raw.get("password")
            )

        # 解析 hosts_file 相对路径（基于 config_dir）
        hosts_file = node_batch_raw.get("hosts_file")
        if hosts_file and not os.path.isabs(hosts_file):
            hosts_file = str((self.config_dir / hosts_file).resolve())

        node_batch = NodeBatchConfig(
            enabled=node_batch_raw.get("enabled", False),
            hosts_file=hosts_file,
            hosts_content=node_batch_raw.get("hosts_content"),
            base_hostname_prefix=node_batch_raw.get("base_hostname_prefix", "node"),
            base_ip_prefix=node_batch_raw.get("base_ip_prefix", "10.0.0"),
            count=node_batch_raw.get("count", 0),
            start_index=node_batch_raw.get("start_index", 1),
            roles=node_batch_raw.get("roles", []),
            storage_template=storage_template,
            auth_template=auth_template
        )

        # 解析NFS配置
        nfs_raw = raw.get("nfs", {})
        nfs = NFSConfig(
            enabled=nfs_raw.get("enabled", True),
            action=nfs_raw.get("action", "share"),
            server=nfs_raw.get("server"),
            export_path=nfs_raw.get("export_path", "/ssd/nfs"),
            client_mount=nfs_raw.get("client_mount", "/data"),
            client_ips=nfs_raw.get("client_ips", [])
        )

        # 解析时间同步
        time_sync_raw = raw.get("time_sync", {})
        time_sync = TimeSyncConfig(
            server=time_sync_raw.get("server"),
            timezone=time_sync_raw.get("timezone", "Asia/Shanghai"),
            dns_servers=time_sync_raw.get("dns_servers", "223.5.5.5")
        )

        # 解析节点侧联网代理（跳板机上跑 http 代理，节点 apt/在线下载走它；不配置=直连）
        node_proxy_raw = raw.get("node_proxy", {})
        node_proxy = NodeProxyConfig(
            address=node_proxy_raw.get("address", ""),
            no_proxy=node_proxy_raw.get("no_proxy", NodeProxyConfig.no_proxy),
        )

        # 解析网络配置
        network_raw = raw.get("network", {})

        # 解析新格式 - 独立网络类型配置
        management = self._parse_network_type_config(network_raw.get("management"))
        compute = self._parse_network_type_config(network_raw.get("compute"))
        storage = self._parse_network_type_config(network_raw.get("storage"))

        # 解析ib_write_bw测试参数
        ib_write_bw_raw = network_raw.get("ib_write_bw", {})
        ib_write_bw = None
        if ib_write_bw_raw:
            ib_write_bw = IBWriteBWConfig(
                duration=ib_write_bw_raw.get("duration", 10),
                size=ib_write_bw_raw.get("size", 65536),
                port_base=ib_write_bw_raw.get("port_base", 18500),
                min_bandwidth_percent=ib_write_bw_raw.get("min_bandwidth_percent", 90.0)
            )

        # 解析设备一致性检查配置（step 00），写错在这里就报错
        device_check_raw = network_raw.get("device_consistency_check")
        device_consistency_check = (
            self._parse_device_check_config(device_check_raw) if device_check_raw else None
        )

        # 旧格式的 nics（pattern 匹配）和 nic_rename（udev 改名）两段已随 nic_mapper / nic_renamer
        # 一起删除：从来没有消费方。写了这两段的配置现在会被静默忽略
        network = NetworkConfig(
            management=management,
            compute=compute,
            storage=storage,
            ib_write_bw=ib_write_bw,
            device_consistency_check=device_consistency_check,
            # 旧格式字段
            compute_nics=network_raw.get("compute_nics", []),
            storage_nics=network_raw.get("storage_nics", []),
            management_nics=network_raw.get("management_nics", [])
        )

        # 如果启用了批量节点配置，生成批量节点
        if node_batch.enabled:
            batch_nodes = self._generate_batch_nodes(node_batch, raw.get("nodes_override", []))
            # 合并批量节点和个别节点
            all_nodes = self._merge_nodes(batch_nodes, nodes)
        else:
            all_nodes = nodes

        # 解析 SSH 免密配置
        ssh_key_raw = raw.get("ssh_key", {})
        # 无论是否配置 ssh_key，都创建默认配置
        ssh_key = SSHKeyConfig(
            enabled=ssh_key_raw.get("enabled", True),
            users=ssh_key_raw.get("users"),  # None 表示自动检测部署用户
            private_key=ssh_key_raw.get("private_key"),
            public_key=ssh_key_raw.get("public_key")
        )

        # 解析部署执行配置
        deployment_raw = raw.get("deployment", {})
        deployment = DeploymentConfig(
            parallel=deployment_raw.get("parallel", True),
            max_workers=deployment_raw.get("max_workers", 2),
            timeout=deployment_raw.get("timeout", 300),
            retry=deployment_raw.get("retry", 0),
            continue_on_failure=deployment_raw.get("continue_on_failure", False)
        )

        # nfs.server 显式指定的节点补充 nfs_server 角色
        # nfs_server_node/client_nodes 按角色查找，仅写 nfs.server 不加角色时
        # step_34 会因找不到服务器而跳过配置
        if nfs and nfs.server:
            for node in all_nodes:
                if node.hostname == nfs.server and "nfs_server" not in node.roles:
                    node.roles.append("nfs_server")

        return ClusterConfig(
            name=cluster_raw.get("name", "gpu-cluster"),
            description=cluster_raw.get("description", ""),
            deploy_user=cluster_raw.get("deploy_user"),
            jumphost=jumphost,
            nodes=all_nodes,
            node_batch=node_batch,
            nfs=nfs,
            time_sync=time_sync,
            node_proxy=node_proxy,
            network=network,
            ssh_key=ssh_key,
            deployment=deployment
        )

    def _generate_batch_nodes(self, node_batch: NodeBatchConfig, overrides: List[Dict]) -> List[NodeConfig]:
        """
        生成批量节点配置

        Args:
            node_batch: 批量节点配置
            overrides: 覆盖配置列表

        Returns:
            批量节点列表
        """
        nodes = []

        # 处理hosts文件或内容
        if node_batch.hosts_file or node_batch.hosts_content:
            nodes = self._parse_hosts_batch_nodes(node_batch)
        else:
            # 基于模板生成节点
            nodes = self._generate_template_batch_nodes(node_batch)

        # 应用覆盖配置
        if overrides:
            nodes = self._apply_node_overrides(nodes, overrides)

        return nodes

    def _parse_hosts_batch_nodes(self, node_batch: NodeBatchConfig) -> List[NodeConfig]:
        """
        解析hosts格式的批量节点

        Args:
            node_batch: 批量节点配置

        Returns:
            批量节点列表
        """
        nodes = []

        try:
            from src.utils.hosts_parser import HostsParser
            parser = HostsParser()

            # 优先使用文件内容
            if node_batch.hosts_content:
                parsed_nodes = parser.parse_content(node_batch.hosts_content)
            elif node_batch.hosts_file:
                parsed_nodes = parser.parse_file(node_batch.hosts_file)
            else:
                return nodes

            # 转换为NodeConfig
            for parsed_node in parsed_nodes:
                storage = None
                if node_batch.storage_template:
                    # 创建存储配置的副本
                    storage = StorageConfig(
                        type=node_batch.storage_template.type,
                        device=node_batch.storage_template.device,
                        devices=node_batch.storage_template.devices.copy(),
                        mount_point=node_batch.storage_template.mount_point,
                        filesystem=node_batch.storage_template.filesystem,
                        format_disk=node_batch.storage_template.format_disk
                    )

                # 从auth_template获取认证信息
                auth_username = None
                auth_password = None
                auth_private_key = None
                if node_batch.auth_template:
                    auth_username = node_batch.auth_template.username
                    auth_password = node_batch.auth_template.password
                    auth_private_key = node_batch.auth_template.private_key

                node = NodeConfig(
                    hostname=parsed_node['hostname'],
                    ip=parsed_node['ip'],
                    roles=node_batch.roles.copy(),
                    storage=storage,
                    username=auth_username,
                    password=auth_password,
                    private_key=auth_private_key
                )
                nodes.append(node)

        except ImportError:
            print("警告: 无法导入HostsParser，跳过hosts文件解析")
        except Exception as e:
            print(f"警告: 解析hosts配置失败: {e}")

        return nodes

    def _generate_template_batch_nodes(self, node_batch: NodeBatchConfig) -> List[NodeConfig]:
        """
        基于模板生成批量节点

        Args:
            node_batch: 批量节点配置

        Returns:
            批量节点列表
        """
        nodes = []

        # 从auth_template获取认证信息
        auth_username = None
        auth_password = None
        auth_private_key = None
        if node_batch.auth_template:
            auth_username = node_batch.auth_template.username
            auth_password = node_batch.auth_template.password
            auth_private_key = node_batch.auth_template.private_key

        for i in range(node_batch.start_index, node_batch.start_index + node_batch.count):
            hostname = f"{node_batch.base_hostname_prefix}{i:02d}"
            ip = f"{node_batch.base_ip_prefix}.{i}"

            storage = None
            if node_batch.storage_template:
                # 为每个节点创建存储配置的副本
                storage = StorageConfig(
                    type=node_batch.storage_template.type,
                    device=node_batch.storage_template.device,
                    devices=node_batch.storage_template.devices.copy(),
                    mount_point=node_batch.storage_template.mount_point,
                    filesystem=node_batch.storage_template.filesystem,
                    format_disk=node_batch.storage_template.format_disk
                )

            node = NodeConfig(
                hostname=hostname,
                ip=ip,
                roles=node_batch.roles.copy(),
                storage=storage,
                username=auth_username,
                password=auth_password,
                private_key=auth_private_key
            )
            nodes.append(node)

        return nodes

    def _apply_node_overrides(self, batch_nodes: List[NodeConfig], overrides: List[Dict]) -> List[NodeConfig]:
        """
        应用节点覆盖配置

        Args:
            batch_nodes: 批量节点列表
            overrides: 覆盖配置列表

        Returns:
            应用覆盖后的节点列表
        """
        # 创建查找字典
        batch_dict = {node.hostname: node for node in batch_nodes}

        # 应用覆盖
        for override in overrides:
            hostname = override.get("hostname")
            if not hostname:
                continue

            if hostname in batch_dict:
                # 更新现有节点
                node = batch_dict[hostname]

                # 更新IP
                if "ip" in override:
                    node.ip = override["ip"]

                # 更新角色
                if "roles" in override:
                    node.roles = override["roles"]

                # 更新存储配置
                if "storage" in override:
                    storage_raw = override["storage"]
                    if node.storage:
                        # 更新现有存储配置
                        if "type" in storage_raw:
                            node.storage.type = storage_raw["type"]
                        if "device" in storage_raw:
                            node.storage.device = storage_raw["device"]
                        if "devices" in storage_raw:
                            node.storage.devices = storage_raw["devices"]
                        if "mount_point" in storage_raw:
                            node.storage.mount_point = storage_raw["mount_point"]
                        if "filesystem" in storage_raw:
                            node.storage.filesystem = storage_raw["filesystem"]
                        if "format_disk" in storage_raw:
                            node.storage.format_disk = storage_raw["format_disk"]
                    elif storage_raw:
                        # 创建新的存储配置
                        node.storage = StorageConfig(
                            type=storage_raw.get("type", "single"),
                            device=storage_raw.get("device"),
                            devices=storage_raw.get("devices", []),
                            mount_point=storage_raw.get("mount_point", "/ssd"),
                            filesystem=storage_raw.get("filesystem", "ext4"),
                            format_disk=storage_raw.get("format_disk", False)
                        )
            else:
                # 添加新节点
                storage_raw = override.get("storage", {})
                storage = None
                if storage_raw:
                    storage = StorageConfig(
                        type=storage_raw.get("type", "single"),
                        device=storage_raw.get("device"),
                        devices=storage_raw.get("devices", []),
                        mount_point=storage_raw.get("mount_point", "/ssd"),
                        filesystem=storage_raw.get("filesystem", "ext4"),
                        format_disk=storage_raw.get("format_disk", False)
                    )

                node = NodeConfig(
                    hostname=hostname,
                    ip=override.get("ip", ""),
                    roles=override.get("roles", []),
                    storage=storage
                )
                batch_dict[hostname] = node

        return list(batch_dict.values())

    def _merge_nodes(self, batch_nodes: List[NodeConfig], individual_nodes: List[NodeConfig]) -> List[NodeConfig]:
        """
        合并批量节点和个别节点

        Args:
            batch_nodes: 批量节点列表
            individual_nodes: 个别节点列表

        Returns:
            合并后的节点列表
        """
        # 创建查找字典
        node_dict = {}

        # 先添加批量节点
        for node in batch_nodes:
            node_dict[node.hostname] = node

        # 添加或覆盖个别节点
        for node in individual_nodes:
            node_dict[node.hostname] = node

        return list(node_dict.values())

    def _parse_network_type_config(self, raw: Optional[Dict]) -> Optional[NetworkTypeConfig]:
        """
        解析单个网络类型配置

        Args:
            raw: 原始配置字典

        Returns:
            NetworkTypeConfig 或 None
        """
        if not raw:
            return None

        return NetworkTypeConfig(
            description=raw.get("description", ""),
            interfaces=raw.get("interfaces", []),
            rdma_devices=raw.get("rdma_devices", []),
            enabled=raw.get("enabled", True),
            skip_performance_test=raw.get("skip_performance_test", False),
            skip_inter_host_test=raw.get("skip_inter_host_test", False),
            theoretical_bandwidth_gbps=raw.get("theoretical_bandwidth_gbps", 100.0)
        )

    # network.device_consistency_check 接受的字段。DeviceCheckConfig 里的 expected_*_count 和
    # *_name_pattern 在代码里没有消费方，写进配置等于配了不生效，所以不接受
    DEVICE_CHECK_KEYS = ("enabled", "check_items", "check_rdma", "check_ethernet",
                         "check_gpu", "check_nvme", "tolerance_level")
    DEVICE_CHECK_ITEMS = {
        "network_adapters": ("check_rdma", "check_ethernet"),
        "gpu_cards": ("check_gpu",),
        "nvme_disks": ("check_nvme",),
    }

    def _parse_device_check_config(self, raw: Dict) -> DeviceCheckConfig:
        """
        解析 step 00 的设备一致性检查配置

        Args:
            raw: network.device_consistency_check 的原始内容

        Returns:
            DeviceCheckConfig

        Raises:
            ValueError: 含不支持的项、类型不对或容忍级别非法
        """
        where = "network.device_consistency_check"
        if not isinstance(raw, dict):
            raise ValueError(f"{where} 必须是键值对")

        unknown = sorted(set(raw) - set(self.DEVICE_CHECK_KEYS))
        if unknown:
            raise ValueError(
                f"{where} 含不支持的字段: {', '.join(unknown)}；可用: {', '.join(self.DEVICE_CHECK_KEYS)}"
            )

        values = {key: raw[key] for key in
                  ("enabled", "check_rdma", "check_ethernet", "check_gpu", "check_nvme") if key in raw}
        for key, value in values.items():
            if not isinstance(value, bool):
                raise ValueError(f"{where}.{key} 必须是 true 或 false，当前: {value!r}")

        tolerance = raw.get("tolerance_level", "strict")
        if tolerance not in ("strict", "moderate", "lenient"):
            raise ValueError(
                f"{where}.tolerance_level 必须是 strict / moderate / lenient，当前: {tolerance!r}"
            )

        config = DeviceCheckConfig(tolerance_level=tolerance, **values)

        # check_items 是列表写法，给出时由它决定检查哪几类设备
        items = raw.get("check_items")
        if items is not None:
            if not isinstance(items, list):
                raise ValueError(f"{where}.check_items 必须是列表")
            bad = [str(item) for item in items if item not in self.DEVICE_CHECK_ITEMS]
            if bad:
                raise ValueError(
                    f"{where}.check_items 含未知项: {', '.join(bad)}；"
                    f"可用: {', '.join(self.DEVICE_CHECK_ITEMS)}"
                )
            for field_name in ("check_rdma", "check_ethernet", "check_gpu", "check_nvme"):
                setattr(config, field_name, False)
            for item in items:
                for field_name in self.DEVICE_CHECK_ITEMS[item]:
                    setattr(config, field_name, True)

        return config

    def _parse_versions_config(self, raw: Dict) -> VersionsConfig:
        """解析版本配置"""
        # 解析CUDA
        cuda_raw = raw.get("cuda", {})
        cuda = CudaConfig(
            mode=cuda_raw.get("mode", "install"),
            version=cuda_raw.get("version", "12.8"),
            toolkit_file=cuda_raw.get("toolkit_file"),
            download_url=cuda_raw.get("download_url"),
            local_file=cuda_raw.get("local_file"),
            checksum=cuda_raw.get("checksum"),
            file_size=cuda_raw.get("file_size")
        )

        # 解析NVIDIA驱动
        driver_raw = raw.get("nvidia_driver", {})
        nvidia_driver = NvidiaDriverConfig(
            mode=driver_raw.get("mode", "install"),
            version=driver_raw.get("version", "590.48.01"),
            file=driver_raw.get("file"),
            download_url=driver_raw.get("download_url"),
            local_file=driver_raw.get("local_file"),
            fabricmanager_local_file=driver_raw.get("fabricmanager_local_file"),
            checksum=driver_raw.get("checksum"),
            file_size=driver_raw.get("file_size")
        )

        # 解析MLNX_OFED
        mlnx_raw = raw.get("mlnx_ofed", {})
        # enabled=false时强制mode=keep，不安装
        mlnx_enabled = mlnx_raw.get("enabled", False)
        if not mlnx_enabled:
            mlnx_mode = "keep"
        else:
            mlnx_mode = mlnx_raw.get("mode", "install")
        mlnx_ofed = MlnxOfedConfig(
            enabled=mlnx_enabled,
            mode=mlnx_mode,
            version=mlnx_raw.get("version", "24.10-2.1.8.0"),
            file=mlnx_raw.get("file"),
            download_url=mlnx_raw.get("download_url"),
            local_file=mlnx_raw.get("local_file"),
            checksum=mlnx_raw.get("checksum"),
            file_size=mlnx_raw.get("file_size")
        )

        # 解析内核配置
        kernel_raw = raw.get("kernel", {})
        kernel = KernelConfig(
            mode=kernel_raw.get("mode", "keep"),
            keep=kernel_raw.get("keep", {"lock_version": True, "update_grub": True}),
            specify=kernel_raw.get("specify", {"version": None})
        )

        # 解析Kdump：写错的字段名在加载时报告，不让它悄悄不起作用
        kdump_raw = raw.get("kdump") or {}
        unknown = sorted(set(kdump_raw) - {"enabled", "crashkernel", "crash_dir"})
        if unknown:
            raise ValueError(
                f"kdump 含不支持的字段: {', '.join(unknown)}；可用: enabled, crashkernel, crash_dir")
        kdump = KdumpConfig(
            enabled=kdump_raw.get("enabled", True),
            crashkernel=kdump_raw.get("crashkernel"),
            crash_dir=kdump_raw.get("crash_dir", "/var/crash")
        )

        # 解析OpenSSH
        openssh_raw = raw.get("openssh", {})
        openssh = OpenSSHConfig(
            min_version=openssh_raw.get("min_version", "1:8.9p1-3ubuntu0.10"),
            auto_upgrade=openssh_raw.get("auto_upgrade", True)
        )

        # 解析APT镜像源
        apt_mirror_raw = raw.get("apt_mirror", {})
        apt_mirror = AptMirrorConfig(
            enabled=apt_mirror_raw.get("enabled", False),
            mirror=apt_mirror_raw.get("mirror", "tuna")
        )

        # 解析NCCL
        nccl_raw = raw.get("nccl", {})
        nccl = NCCLConfig(
            enabled=nccl_raw.get("enabled", False),
            install_method=nccl_raw.get("install_method", "source"),
            install_path=nccl_raw.get("install_path", "/home/ubuntu/nccl"),
            download_url=nccl_raw.get("download_url", None),
            compile_jobs=nccl_raw.get("compile_jobs", None)
        )

        # 解析性能测试软件包配置
        test_raw = raw.get("test_packages", {})
        # 写错的口径名如果被当成默认值，给客户的报告会悄悄变成内部口径，所以在这里就报错
        report_audience = test_raw.get("report_audience", "internal")
        if report_audience not in REPORT_AUDIENCES:
            raise ValueError(f"test_packages.report_audience 只能是 internal（内部口径）或 customer（客户口径），"
                             f"当前: {report_audience!r}")
        # 可以是一份，也可以是多份（例如两台节点各自的采集包），统一成列表；写错的类型不能被悄悄当成没有参照
        report_baseline = test_raw.get("report_baseline")
        if isinstance(report_baseline, str):
            report_baseline = [report_baseline]
        if report_baseline is not None and (not isinstance(report_baseline, list)
                                            or not all(isinstance(item, str) for item in report_baseline)):
            raise ValueError(f"test_packages.report_baseline 必须是以前测试数据的路径（采集目录或 bundle_*.tar.gz），"
                             f"可以写多个，当前: {report_baseline!r}")
        test_packages = TestPackagesConfig(
            packages_dir=test_raw.get("packages_dir", "packages"),
            cublas_bench=test_raw.get("cublas_bench", None),
            cublas_bench_cuda13=test_raw.get("cublas_bench_cuda13", None),
            cublas_warmup=test_raw.get("cublas_warmup", 20),
            cublas_cuda12_compat=test_raw.get("cublas_cuda12_compat", None),
            gpu_burn=test_raw.get("gpu_burn", None),
            nccl=test_raw.get("nccl", None),
            nccl_tests=test_raw.get("nccl_tests", None),
            openmpi=test_raw.get("openmpi", None),
            work_dir=test_raw.get("work_dir", None),
            build_dir=test_raw.get("build_dir", "/tmp/gpu-test-build"),
            toolkit_dir=test_raw.get("toolkit_dir", "/opt/gpu-test/toolkit"),
            result_dir=test_raw.get("result_dir", "/opt/gpu-test/result"),
            log_dir=test_raw.get("log_dir", "/opt/gpu-test/logs"),
            gpuburn_duration=test_raw.get("gpuburn_duration", 600),
            gpuburn_compile_strategy=test_raw.get("gpuburn_compile_strategy"),
            nccl_test_size=test_raw.get("nccl_test_size", "8G"),
            compile_jobs=test_raw.get("compile_jobs", None),
            compile_strategy=test_raw.get("compile_strategy", "single_node"),
            compile_role=test_raw.get("compile_role", "test_compile"),
            stream=test_raw.get("stream", "STREAM-master.zip"),
            stream_array_size=test_raw.get("stream_array_size", 100000000),
            stream_channels=test_raw.get("stream_channels"),
            stream_mtps=test_raw.get("stream_mtps"),
            stream_triad_gbs_min=test_raw.get("stream_triad_gbs_min"),
            cublas_t=test_raw.get("cublas_t", 200),
            cublas_t_ddd=test_raw.get("cublas_t_ddd", 5),
            cublas_t_sss=test_raw.get("cublas_t_sss", 10),
            nccl_test_items=test_raw.get("nccl_test_items"),
            nccl_test_algos=test_raw.get("nccl_test_algos"),
            nccl_multi_test_items=test_raw.get("nccl_multi_test_items"),
            gpuburn_modes=test_raw.get("gpuburn_modes"),
            gpuburn_temp_warn_c=test_raw.get("gpuburn_temp_warn_c", 88),
            gpuburn_temp_max_c=test_raw.get("gpuburn_temp_max_c", 90),
            sysbench_time=test_raw.get("sysbench_time", 30),
            report_audience=report_audience,
            report_baseline=report_baseline,
        )

        versions = VersionsConfig(
            cuda=cuda,
            nvidia_driver=nvidia_driver,
            mlnx_ofed=mlnx_ofed,
            kernel=kernel,
            kdump=kdump,
            openssh=openssh,
            apt_mirror=apt_mirror,
            nccl=nccl,
            test_packages=test_packages
        )

        # 解析 local_file 相对路径为绝对路径
        # 基准目录为 config_dir 的父目录（即项目根目录，gpu-cluster-deploy/）
        self._resolve_local_file_paths(versions)

        return versions

    def _resolve_local_file_paths(self, config: VersionsConfig):
        """
        将 local_file 中的相对路径解析为绝对路径

        相对路径基于项目根目录（config_dir 的父目录）解析。
        例如: "packages/xxx.zip" → "/path/to/gpu-cluster-deploy/packages/xxx.zip"

        同时解析 test_packages 中的目录路径和包路径。

        Args:
            config: 版本配置对象
        """
        # 项目根目录 = config_dir 的父目录（config/ 的上一级）
        project_root = self.config_dir.parent.resolve()

        # 解析顶层组件的 local_file（含 fabricmanager_local_file）
        for attr_name in ['cuda', 'nvidia_driver', 'mlnx_ofed', 'nccl']:
            component = getattr(config, attr_name, None)
            if not component:
                continue
            for file_attr in ['local_file', 'fabricmanager_local_file']:
                local_file = getattr(component, file_attr, None)
                if local_file and not os.path.isabs(local_file):
                    abs_path = str(project_root / local_file)
                    setattr(component, file_attr, abs_path)

        # 解析 test_packages 中的路径
        tp = config.test_packages
        if tp:
            # 解析 packages_dir：相对路径基于项目根目录
            if tp.packages_dir and not os.path.isabs(tp.packages_dir):
                tp.packages_dir = str(project_root / tp.packages_dir)

            # 客户口径的参照数据：只在控制机上读取，相对路径同样基于项目根目录
            if tp.report_baseline:
                tp.report_baseline = [path if os.path.isabs(path) else str(project_root / path)
                                      for path in tp.report_baseline]

            # 解析目录路径：work_dir, build_dir, toolkit_dir, result_dir, log_dir
            # work_dir 排最前，其余目录可用 ${work_dir} 引用它
            for dir_attr in ['work_dir', 'build_dir', 'toolkit_dir', 'result_dir', 'log_dir']:
                dir_val = getattr(tp, dir_attr, None)
                if not dir_val:
                    continue
                # 占位符必须在 isabs 判断之前展开："${work_dir}/x" 不以 / 开头，
                # 不展开会被当成相对路径拼上本地项目根目录，再作为节点侧路径执行
                dir_val = self._expand_placeholders(dir_val, tp, f"test_packages.{dir_attr}")
                if not os.path.isabs(dir_val):
                    dir_val = str(project_root / dir_val)
                setattr(tp, dir_attr, os.path.normpath(dir_val))

            # 解析包路径：相对路径基于 packages_dir
            packages_dir = tp.packages_dir  # 已解析为绝对路径
            for pkg_attr in ['cublas_bench', 'cublas_bench_cuda13', 'gpu_burn', 'nccl', 'nccl_tests', 'openmpi', 'stream']:
                pkg_val = getattr(tp, pkg_attr, None)
                if pkg_val and not os.path.isabs(pkg_val):
                    setattr(tp, pkg_attr, os.path.join(packages_dir, pkg_val))

    _PLACEHOLDER_RE = re.compile(r"\$\{([^}]+)\}")

    def _expand_placeholders(self, value: str, tp: TestPackagesConfig, where: str) -> str:
        """
        展开 ${xxx} 占位符，xxx 为 test_packages 中已配置的字符串字段（如 work_dir）

        Args:
            value: 待展开的目录值
            tp: test_packages 配置
            where: 字段位置，用于报错

        Returns:
            展开后的目录值

        Raises:
            ValueError: 引用了未配置的字段，或展开后仍残留 $
        """
        def _sub(match):
            name = match.group(1)
            ref = getattr(tp, name, None)
            if not isinstance(ref, str) or not ref:
                raise ValueError(
                    f"{where} 引用了 ${{{name}}}，但 test_packages.{name} 未配置或不是字符串"
                )
            return ref

        # 被引用的字段自身也可能含占位符，多轮展开直到不再变化（循环引用靠轮数上限兜底）
        expanded = value
        for _ in range(10):
            new_val = self._PLACEHOLDER_RE.sub(_sub, expanded)
            if new_val == expanded:
                break
            expanded = new_val

        # 目录最终拼进节点侧命令经 shell 执行，残留的 $ 会被远端 shell 展开成空，必须在此拦下
        if "$" in expanded:
            raise ValueError(
                f"{where} 含有无法解析的变量: {value}（仅支持 ${{字段名}} 写法）"
            )
        return expanded

    def validate(self) -> List[str]:
        """验证配置完整性"""
        errors = []

        if not self.cluster_config:
            errors.append("集群配置未加载")
            return errors

        # jumphost 缺失 = DIRECT 模式（本机即跳板机），是合法形态；只校验配置了 jumphost 时的必备字段
        if self.cluster_config.jumphost and not self.cluster_config.jumphost.host:
            errors.append("跳转服务器IP未配置")

        # 验证节点配置
        if self.cluster_config.node_batch.enabled:
            # 批量节点验证
            if not self.cluster_config.node_batch.hosts_file and not self.cluster_config.node_batch.hosts_content:
                if self.cluster_config.node_batch.count <= 0:
                    errors.append("批量节点数量必须大于0")
                if not self.cluster_config.node_batch.base_hostname_prefix:
                    errors.append("批量节点主机名前缀不能为空")
                if not self.cluster_config.node_batch.base_ip_prefix:
                    errors.append("批量节点IP前缀不能为空")
            # 批量节点必须有 auth_template.username 或 deploy_user
            if not self.cluster_config.node_batch.auth_template or not self.cluster_config.node_batch.auth_template.username:
                if not self.cluster_config.deploy_user:
                    errors.append("批量节点必须指定登录用户 (node_batch.auth_template.username 或 cluster.deploy_user)")
        else:
            # 传统节点验证
            if not self.cluster_config.nodes:
                errors.append("集群节点列表为空")
            else:
                # 验证每个节点
                for i, node in enumerate(self.cluster_config.nodes):
                    if not node.hostname:
                        errors.append(f"节点[{i}]主机名不能为空")
                    if not node.ip:
                        errors.append(f"节点[{i}]IP地址不能为空")
                    # 必须指定登录用户
                    if not node.username:
                        errors.append(f"节点[{i}]必须指定登录用户 (username)")

        # 存储配置校验：逐个写的 nodes[] 和批量节点（共享 storage_template）都要查，
        # 在连集群之前就把"没写盘 / 盘数不够 / 类型写错"拦下来。
        # 批量节点的存储配置内容相同，按内容去重，同一种错误只报一次
        reported = set()
        for node in self.cluster_config.nodes:
            storage = node.storage
            if not storage:
                continue
            key = (storage.type, storage.device, tuple(storage.devices or ()), storage.mount_point)
            if key in reported:
                continue
            reported.add(key)
            try:
                storage._validate()
            except ValueError as e:
                errors.append(f"节点 {node.hostname} 的存储配置错误: {e}")

        return errors

    def get_nfs_server_node(self) -> Optional[NodeConfig]:
        """获取NFS服务器节点"""
        if not self.cluster_config:
            return None
        for node in self.cluster_config.nodes:
            if "nfs_server" in node.roles:
                return node
        return None

    def get_time_server_node(self) -> Optional[NodeConfig]:
        """获取时间服务器节点"""
        if not self.cluster_config:
            return None
        for node in self.cluster_config.nodes:
            if "time_server" in node.roles:
                return node
        return None

    def get_gpu_nodes(self) -> List[NodeConfig]:
        """获取GPU节点列表"""
        if not self.cluster_config:
            return []
        return [node for node in self.cluster_config.nodes if "gpu_node" in node.roles]

    def get_client_nodes(self) -> List[NodeConfig]:
        """获取客户端节点列表（非NFS服务器节点）"""
        if not self.cluster_config:
            return []
        return [node for node in self.cluster_config.nodes if "nfs_server" not in node.roles]

    def get_node_by_hostname(self, hostname: str) -> Optional[NodeConfig]:
        """根据主机名获取节点配置"""
        if not self.cluster_config:
            return None
        for node in self.cluster_config.nodes:
            if node.hostname == hostname:
                return node
        return None

    def get_node_by_ip(self, ip: str) -> Optional[NodeConfig]:
        """根据IP地址获取节点配置"""
        if not self.cluster_config:
            return None
        for node in self.cluster_config.nodes:
            if node.ip == ip:
                return node
        return None

    def get_all_ips(self) -> List[str]:
        """获取所有节点的IP地址"""
        if not self.cluster_config:
            return []
        return [node.ip for node in self.cluster_config.nodes]

    def get_all_hostnames(self) -> List[str]:
        """获取所有节点的主机名"""
        if not self.cluster_config:
            return []
        return [node.hostname for node in self.cluster_config.nodes]

    def get_node_auth_config(self, node_hostname: str) -> Optional[NodeAuthConfig]:
        """
        获取节点的认证配置

        Args:
            node_hostname: 节点主机名

        Returns:
            节点的认证配置，如果未配置则返回jumphost的node_auth
        """
        if not self.cluster_config or not self.cluster_config.jumphost:
            return None

        # 首先检查节点是否有特定的认证配置
        # (此功能可以后续扩展)

        # 返回跳转服务器的节点认证配置
        return self.cluster_config.jumphost.node_auth


def load_configs(config_dir: str = "config") -> tuple:
    """便捷函数：加载所有配置"""
    loader = ConfigLoader(config_dir)
    cluster = loader.load_cluster_config()
    versions = loader.load_versions_config()
    errors = loader.validate()

    if errors:
        raise ValueError(f"配置验证失败: {errors}")

    return cluster, versions, loader
