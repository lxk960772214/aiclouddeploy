"""
CUDA Toolkit 版本匹配（step 24）和 GPU Burn 档位开关的测试（离线）
"""

from unittest.mock import Mock, patch

import pytest

from src.config_loader import VersionsConfig
from src.main import GPUClusterDeploy, parse_args
from src.steps import step_24_cuda_toolkit as cuda_step
from src.steps import step_44_gpuburn
from tests.test_test_steps import HOST, make_step


class TestToolkitVersion:
    @pytest.mark.parametrize("raw, expected", [
        ("13.0.0", "13.0"), ("13.0", "13.0"), ("13.0.88", "13.0"), ("13", "13.0"),
        ("12.8", "12.8"), ("12.4.131", "12.4"), ("13.1,", "13.1"), ("12.8RC", "12.8"),
        ("", None), (None, None), ("unknown", None),
    ])
    def test_only_major_and_minor_matter(self, raw, expected):
        assert cuda_step.toolkit_version(raw) == expected


def cuda_step_for(target, installed):
    step = make_step(cuda_step.CUDAToolkit, [("nvcc -V", installed + "\n", 0)])
    step.versions.cuda.version = target
    return step


class TestCudaStep24:
    @pytest.mark.parametrize("target, installed, configured", [
        ("13.0.0", "13.0,", True),      # 修补版本不同也算同一个版本
        ("13.0.0", "12.8,", False),
        ("13.0.0", "13.1,", False),     # 原来只比主版本号，13.1 也会被当成已安装
        ("12.8", "12.8,", True),
        ("13.1", "13.0,", False),
    ])
    def test_is_configured_compares_major_and_minor(self, target, installed, configured):
        result, detail = cuda_step_for(target, installed).is_configured(HOST)
        assert result is configured
        assert (not configured) == ("版本不匹配" in detail)

    def test_execute_reinstalls_when_minor_differs(self):
        matching, older, empty = "10.0.0.1", "10.0.0.2", "10.0.0.3"
        step = make_step(cuda_step.CUDAToolkit, [])
        step.versions.cuda.version = "13.0.0"
        step._detect_cuda_batch = Mock(return_value={matching: (True, "13.0"), older: (True, "13.1"), empty: (False, None)})
        step._uninstall_cuda_batch = Mock(return_value={older: True})
        step._prepare_package = Mock(return_value={older: "/tmp/cuda.run", empty: "/tmp/cuda.run"})
        step._install_cuda_batch = Mock(return_value={older: {"success": True}, empty: {"success": True}})

        result = step.execute([matching, older, empty])

        assert result.status.name == "SUCCESS"
        step._uninstall_cuda_batch.assert_called_once_with([older])
        step._prepare_package.assert_called_once_with([empty, older])
        step._install_cuda_batch.assert_called_once()
        assert step._install_cuda_batch.call_args[0][0] == [empty, older]

    def test_install_verification_reads_the_version(self):
        step = make_step(cuda_step.CUDAToolkit, [
            ("test -f", "exists\n", 0),
            ("nvcc -V", "13.1,\n", 0),      # 装完后读到的不是目标版本
        ])
        results = step._install_cuda_batch([HOST], {HOST: "/tmp/cuda.run"}, "13.0.0")
        assert results[HOST]["success"] is False
        assert "期望 13.0.0" in results[HOST]["error"] and "13.1" in results[HOST]["error"]

    def test_install_verification_accepts_same_major_minor(self):
        step = make_step(cuda_step.CUDAToolkit, [
            ("test -f", "exists\n", 0), ("chmod +x", "", 0), ("ln -sf", "", 0),
            ("nvcc -V", "13.0,\n", 0),
        ])
        results = step._install_cuda_batch([HOST], {HOST: "/tmp/cuda.run"}, "13.0.0")
        assert results[HOST]["success"] is True
        # 软链接指向次版本目录
        assert step.node.issued("ln -sf /usr/local/cuda-13.0 /usr/local/cuda")


class TestGpuburnModeSwitch:
    def test_config_only_tc(self):
        step = make_step(step_44_gpuburn.GPUBurnTest, [])
        assert step._test_modes() == [("tc", "-tc")]                 # 不配置 = 只测 Tensor Core
        step.versions.test_packages.gpuburn_modes = ["dp", "sp", "tc"]
        assert step._test_modes() == [("dp", "-d"), ("sp", ""), ("tc", "-tc")]

    def test_command_line_switch(self):
        with patch("sys.argv", ["main.py", "--step", "44", "--gpuburn-modes", "tc"]):
            assert parse_args().gpuburn_modes == ["tc"]
        with patch("sys.argv", ["main.py", "--gpuburn-modes", "tc", "--gpuburn-modes", "dp"]):
            assert parse_args().gpuburn_modes == ["tc", "dp"]
        with patch("sys.argv", ["main.py"]):
            assert parse_args().gpuburn_modes is None

    def test_command_line_overrides_versions_file(self):
        with patch.object(GPUClusterDeploy, "__init__", return_value=None):
            deploy = GPUClusterDeploy()
        deploy.logger = Mock()
        deploy.versions = VersionsConfig()
        deploy.versions.test_packages.gpuburn_modes = ["dp", "sp", "tc"]
        deploy.load_config = Mock(return_value=True)
        deploy.init_ssh = Mock(return_value=False)      # 到连接集群这一步就停

        deploy.run(steps=["44"], gpuburn_modes=["tc"])

        assert deploy.versions.test_packages.gpuburn_modes == ["tc"]
        assert "只跑这些档位" in deploy.logger.info.call_args_list[-1].args[0]

    def test_unknown_mode_is_rejected(self):
        with patch("sys.argv", ["main.py", "--gpuburn-modes", "fp8"]):
            with pytest.raises(SystemExit):
                parse_args()
