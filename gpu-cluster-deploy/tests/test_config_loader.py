"""
配置加载器单元测试
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

# 添加src到路径
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from config_loader import (
    ConfigLoader, JumphostConfig, NodeConfig, StorageConfig,
    KernelConfig, CudaConfig, NvidiaDriverConfig
)


class TestJumphostConfig(unittest.TestCase):
    """跳转服务器配置测试"""

    def test_key_auth_config(self):
        """测试密钥认证配置"""
        config = JumphostConfig(
            host="192.168.1.1",
            port=22,
            auth_type="key",
            username="ubuntu",
            private_key="~/.ssh/id_rsa"
        )
        self.assertEqual(config.host, "192.168.1.1")
        self.assertEqual(config.auth_type, "key")

    def test_password_auth_config(self):
        """测试密码认证配置"""
        config = JumphostConfig(
            host="192.168.1.1",
            port=2222,
            auth_type="password",
            username="admin",
            password="secret"
        )
        self.assertEqual(config.port, 2222)
        self.assertEqual(config.auth_type, "password")

    def test_auth_type_default(self):
        """测试认证类型默认为 key"""
        config = JumphostConfig(host="192.168.1.1")
        self.assertEqual(config.auth_type, "key")
        self.assertEqual(config.port, 22)


class TestStorageConfig(unittest.TestCase):
    """存储配置测试"""

    def test_single_disk_config(self):
        """测试单盘配置"""
        config = StorageConfig(
            type="single",
            device="/dev/nvme0n1",
            mount_point="/ssd"
        )
        self.assertEqual(config.type, "single")
        self.assertEqual(config.device, "/dev/nvme0n1")

    def test_raid_config(self):
        """测试RAID配置"""
        config = StorageConfig(
            type="raid10",
            devices=["/dev/nvme0n1", "/dev/nvme1n1", "/dev/nvme2n1", "/dev/nvme3n1"],
            mount_point="/ssd"
        )
        self.assertEqual(config.type, "raid10")
        self.assertEqual(len(config.devices), 4)


class TestKernelConfig(unittest.TestCase):
    """内核配置测试"""

    def test_keep_mode(self):
        """测试保持默认模式"""
        config = KernelConfig(mode="keep")
        self.assertEqual(config.mode, "keep")
        self.assertTrue(config.keep.get("lock_version", True))

    def test_specify_mode(self):
        """测试指定版本模式"""
        config = KernelConfig(
            mode="specify",
            specify={"version": "5.15.0-91-generic"}
        )
        self.assertEqual(config.mode, "specify")
        self.assertEqual(config.specify.get("version"), "5.15.0-91-generic")


class TestConfigLoader(unittest.TestCase):
    """配置加载器测试"""

    def setUp(self):
        """创建临时配置目录"""
        self.temp_dir = tempfile.mkdtemp()
        self.config_dir = Path(self.temp_dir) / "config"
        self.config_dir.mkdir()

    def tearDown(self):
        """清理临时目录"""
        import shutil
        shutil.rmtree(self.temp_dir)

    def test_load_cluster_config(self):
        """测试加载集群配置"""
        # 创建测试配置文件
        config_content = """
cluster:
  name: test-cluster

jumphost:
  host: "192.168.1.1"
  port: 22
  auth:
    type: "key"
    username: "ubuntu"
    private_key: "~/.ssh/id_rsa"

nodes:
  - hostname: "node-01"
    ip: "10.0.0.1"
    roles:
      - gpu_node
    storage:
      type: "single"
      device: "/dev/nvme0n1"
      mount_point: "/ssd"
"""
        config_file = self.config_dir / "cluster.yaml"
        config_file.write_text(config_content)

        loader = ConfigLoader(str(self.config_dir))
        cluster = loader.load_cluster_config()

        self.assertEqual(cluster.name, "test-cluster")
        self.assertEqual(len(cluster.nodes), 1)
        self.assertEqual(cluster.nodes[0].hostname, "node-01")

    def test_load_versions_config(self):
        """测试加载版本配置"""
        config_content = """
cuda:
  version: "12.8"

nvidia_driver:
  version: "590.48.01"

kernel:
  mode: "keep"
"""
        config_file = self.config_dir / "versions.yaml"
        config_file.write_text(config_content)

        loader = ConfigLoader(str(self.config_dir))
        versions = loader.load_versions_config()

        self.assertEqual(versions.cuda.version, "12.8")
        self.assertEqual(versions.nvidia_driver.version, "590.48.01")
        self.assertEqual(versions.kernel.mode, "keep")

    def _load_test_packages(self, test_packages_yaml: str):
        """加载只含 test_packages 段的版本配置"""
        (self.config_dir / "versions.yaml").write_text(f"test_packages:\n{test_packages_yaml}")
        return ConfigLoader(str(self.config_dir)).load_versions_config().test_packages

    def test_work_dir_placeholder_expanded(self):
        """${work_dir} 展开为节点侧路径，不能被当成相对路径拼上本地项目根"""
        tp = self._load_test_packages("""
  work_dir: "/pkjqr1/para/"
  build_dir: "${work_dir}/test_run/build"
  toolkit_dir: "${work_dir}/test_run/toolkit"
  log_dir: "/opt/gpu-test/logs"
""")
        self.assertEqual(tp.work_dir, "/pkjqr1/para")
        self.assertEqual(tp.build_dir, "/pkjqr1/para/test_run/build")
        self.assertEqual(tp.toolkit_dir, "/pkjqr1/para/test_run/toolkit")
        # 不含占位符的绝对路径原样保留
        self.assertEqual(tp.log_dir, "/opt/gpu-test/logs")

    def test_relative_dirs_resolved_from_project_root(self):
        """相对 work_dir 和不含占位符的相对目录仍按项目根目录解析（原有行为不变）"""
        tp = self._load_test_packages("""
  work_dir: "test_run"
  build_dir: "${work_dir}/build"
  toolkit_dir: "test_run/toolkit"
""")
        project_root = self.config_dir.parent.resolve()
        self.assertEqual(tp.work_dir, str(project_root / "test_run"))
        self.assertEqual(tp.build_dir, str(project_root / "test_run" / "build"))
        self.assertEqual(tp.toolkit_dir, str(project_root / "test_run" / "toolkit"))

    def test_undefined_placeholder_raises(self):
        """引用未配置的占位符必须在加载配置时报错，不能带病执行"""
        with self.assertRaises(ValueError) as ctx:
            self._load_test_packages("""
  toolkit_dir: "${work_dir}/test_run/toolkit"
""")
        self.assertIn("test_packages.toolkit_dir", str(ctx.exception))
        self.assertIn("work_dir", str(ctx.exception))

    def test_unbraced_variable_raises(self):
        """$work_dir 这类写法无法展开，同样在加载配置时报错"""
        with self.assertRaises(ValueError):
            self._load_test_packages("""
  work_dir: "/pkjqr1/para"
  toolkit_dir: "$work_dir/test_run/toolkit"
""")

    # ---- 跳板机配置的校验在 ConfigLoader.validate()，JumphostConfig 本身不校验 ----

    def _load_cluster(self, cluster_yaml: str):
        """加载只含给定内容的集群配置"""
        (self.config_dir / "cluster.yaml").write_text(cluster_yaml)
        loader = ConfigLoader(str(self.config_dir))
        return loader, loader.load_cluster_config()

    def test_jumphost_without_host_is_a_config_error(self):
        """配置了 jumphost 段但没写 host：加载不抛异常，由 validate() 报错"""
        loader, cluster = self._load_cluster("""
cluster:
  name: "c1"
jumphost:
  host: ""
  auth:
    username: "root"
nodes:
  - hostname: "node-01"
    ip: "10.0.0.1"
    username: "root"
""")
        self.assertEqual(cluster.jumphost.host, "")
        self.assertIn("跳转服务器IP未配置", loader.validate())

    def test_no_jumphost_is_direct_mode(self):
        """没配 jumphost = 本机即跳板机（DIRECT 模式），是合法配置"""
        loader, cluster = self._load_cluster("""
cluster:
  name: "c1"
nodes:
  - hostname: "node-01"
    ip: "10.0.0.1"
    username: "root"
""")
        self.assertIsNone(cluster.jumphost)
        self.assertEqual(loader.validate(), [])

    # ---- network.device_consistency_check → step 00 的检查配置 ----

    def _load_network(self, network_yaml: str):
        """加载只含 network 段的集群配置，返回解析出的 DeviceCheckConfig"""
        loader, cluster = self._load_cluster(f"cluster:\n  name: \"c1\"\nnetwork:\n{network_yaml}")
        return cluster.network.device_consistency_check

    def test_device_check_config_defaults_when_absent(self):
        """不配 device_consistency_check 时为 None，步骤用内置默认值"""
        self.assertIsNone(self._load_network("  nics: {}\n"))

    def test_device_check_config_with_check_items(self):
        """check_items 决定检查哪几类设备；容忍级别生效"""
        check = self._load_network("""
  device_consistency_check:
    enabled: true
    check_items:
      - network_adapters
      - gpu_cards
    tolerance_level: moderate
""")
        self.assertTrue(check.enabled)
        self.assertTrue(check.check_rdma)
        self.assertTrue(check.check_ethernet)
        self.assertTrue(check.check_gpu)
        self.assertFalse(check.check_nvme)
        self.assertEqual(check.tolerance_level, "moderate")

    def test_device_check_config_with_explicit_switches(self):
        """不写 check_items 时也可以直接用布尔开关"""
        check = self._load_network("""
  device_consistency_check:
    enabled: false
    check_nvme: true
""")
        self.assertFalse(check.enabled)
        self.assertTrue(check.check_rdma)   # 未写的保持模型默认值
        self.assertTrue(check.check_nvme)
        self.assertEqual(check.tolerance_level, "strict")

    def test_device_check_config_rejects_unknown_field(self):
        """写了代码不认的字段要在加载配置时报错，不能配了不生效"""
        with self.assertRaises(ValueError) as ctx:
            self._load_network("""
  device_consistency_check:
    expected_gpu_count: 8
""")
        self.assertIn("expected_gpu_count", str(ctx.exception))

    def test_device_check_config_rejects_bad_tolerance(self):
        """容忍级别写错要报错"""
        with self.assertRaises(ValueError) as ctx:
            self._load_network("""
  device_consistency_check:
    tolerance_level: relaxed
""")
        self.assertIn("relaxed", str(ctx.exception))

    def test_step_00_uses_configured_device_check(self):
        """step 00 从 cluster 配置里取检查配置"""
        from src.steps.step_0_device_check import Step0DeviceCheck

        loader, cluster = self._load_cluster("""
cluster:
  name: "c1"
network:
  device_consistency_check:
    enabled: false
""")
        step = Step0DeviceCheck(config=cluster, ssh_manager=None, logger=None)
        self.assertFalse(step.device_check_config.enabled)


if __name__ == "__main__":
    unittest.main()
