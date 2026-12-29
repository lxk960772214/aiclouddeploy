"""
性能测试步骤（40~46）的流程测试（离线）

用一台"假节点"按命令内容给出应答，检查每个步骤：
发出了哪些命令、怎样判定成功与失败。输出格式的样本复用 test_bench_parsers.py。
"""

import inspect
import os
import re
from unittest.mock import Mock, patch

import pytest

from src.config_loader import VersionsConfig
from src.models.cluster import ClusterConfig, NodeConfig
from src.main import GPUClusterDeploy
from src.ssh_manager import SSHResult
from src.steps import (step_40_cublas_bench, step_41_nccl_single_node, step_42_nccl_cardpair,
                       step_43_sysbench, step_44_gpuburn, step_45_nccl_multinode, step_46_stream,
                       step_47_report)
from src.steps.base import BaseStep, StepResult, StepStatus
from src.report import collect
from src.utils import bench_parsers as bp
from src.utils.logger import DeployLogger
from tests.test_bench_parsers import DMIDECODE, GPUBURN_OK, NCCL_ALL_REDUCE, NCCL_FAILED, STREAM_OUTPUT

HOST = "10.20.48.2"
TOOLKIT = "/opt/gpu-test/toolkit"
RESULT = "/opt/gpu-test/result"


class FakeNode:
    """按命令内容应答：规则从上往下找第一条命中的，都没命中就返回成功且无输出

    一条规则的输出可以写成列表：同一个命令反复执行时依次给出列表里的内容（最后一项重复使用）。
    """

    def __init__(self, rules):
        self.rules = rules
        self.commands = []

    def run(self, command):
        self.commands.append(command)
        for index, (pattern, stdout, rc) in enumerate(self.rules):
            if pattern in command:
                if isinstance(stdout, list):
                    if len(stdout) > 1:
                        self.rules[index] = (pattern, stdout[1:], rc)
                    return rc, stdout[0]
                return rc, stdout
        return 0, ""

    def issued(self, pattern):
        return [command for command in self.commands if pattern in command]


COMMON = [
    ("hostname", "gpu02\n", 0),
    ("mkdir -p", "", 0),
    ("nvidia-smi --query-gpu=count", "8\n", 0),
    ("nvidia-smi --query-gpu=compute_cap", "9.0\n", 0),
    ("cat >", "", 0),
]


def make_step(step_cls, rules, versions=None):
    node = FakeNode(rules)
    ssh = Mock()
    ssh.is_proxy_mode = False
    ssh.copy_file_to_host = Mock(return_value=True)

    def execute_on_host(host, command, **kwargs):
        rc, stdout = node.run(command)
        return SSHResult(success=rc == 0, exit_code=rc, stdout=stdout, stderr="", host=host, command=command)

    ssh.execute_on_host = execute_on_host
    config = ClusterConfig(nodes=[NodeConfig(hostname="gpu02", ip=HOST, username="ubuntu")])
    step = step_cls(config=config, ssh_manager=ssh, batch_executor=None, logger=Mock(),
                    versions=versions or VersionsConfig())
    step.node = node
    return step


def logged(step):
    return "\n".join(str(call.args[0]) for level in ("info", "warning", "error")
                     for call in getattr(step.logger, level).call_args_list)


# ---------------------------------------------------------------------------
# step 46 STREAM
# ---------------------------------------------------------------------------
def stream_rules(stream_output=STREAM_OUTPUT, threads="96"):
    return COMMON + [
        ("lscpu", "Core(s) per socket:      48\nSocket(s):             2\n", 0),
        ("./stream > ", "", 0),
        (f"cat {RESULT}/stream_gpu02.log",
         stream_output.replace("Number of Threads requested = 96", f"Number of Threads requested = {threads}")
                          .replace("Number of Threads counted = 96", f"Number of Threads counted = {threads}"), 0),
        ("dmidecode -t memory", DMIDECODE, 0),
    ]


class TestStep46Stream:
    def test_runs_with_one_thread_per_physical_core(self):
        step = make_step(step_46_stream.StreamMemoryTest, stream_rules())
        result = step._run_test_on_host(HOST)

        assert result["success"] is True
        assert result["triad_gbs"] == pytest.approx(244.262)
        assert result["threads"] == 96
        # 物理核 = 每颗 48 核 × 2 颗，线程绑定到核上
        assert step.node.issued("OMP_NUM_THREADS=96 OMP_PROC_BIND=close OMP_PLACES=cores ./stream")
        # 样本内存信息：3 条内存、3 个通道、4400 MT/s → 3 × 4400 MT/s × 8 B = 105.6 GB/s
        assert result["theory"]["theory_gbs"] == pytest.approx(105.6)
        assert result["verdict"] == bp.PASS
        assert step.node.issued(f"cat > {RESULT}/stream_summary_gpu02.log")

    def test_configured_channels_override_the_inventory(self):
        step = make_step(step_46_stream.StreamMemoryTest, stream_rules())
        step.versions.test_packages.stream_channels = 1
        # 1 通道 → 35.2 GB/s，实测远超理论值：这里只验证配置优先于 dmidecode
        result = step._run_test_on_host(HOST)
        assert result["theory"]["effective_channels"] == 1
        assert result["theory"]["note"] == "通道数按配置指定"

    def test_low_bandwidth_fails(self):
        slow = STREAM_OUTPUT.replace("244262.0", "30000.0")
        step = make_step(step_46_stream.StreamMemoryTest, stream_rules(slow))
        result = step._run_test_on_host(HOST)
        # 30 GB/s 是理论值 105.6 GB/s 的 28%
        assert result["success"] is False
        assert result["verdict"] == bp.FAIL

    def test_missing_triad_is_a_failure_without_theory(self):
        step = make_step(step_46_stream.StreamMemoryTest, stream_rules(stream_output="Killed\n"))
        result = step._run_test_on_host(HOST)
        assert result["success"] is False
        assert result["verdict"] == bp.FAIL
        assert not step.node.issued("dmidecode")

    def test_single_thread_run_is_repeated(self):
        step = make_step(step_46_stream.StreamMemoryTest, stream_rules(threads="1"))
        result = step._run_test_on_host(HOST)
        assert step.node.issued("KMP_AFFINITY=compact OMP_NUM_THREADS=$(nproc) ./stream")
        # 重跑后仍是单线程：结论降为告警
        assert result["verdict"] == bp.WARN

    def test_built_binary_is_reused(self):
        step = make_step(step_46_stream.StreamMemoryTest, [("cat", "source_ok\n100000000\n", 0)])
        assert step._build_stream(HOST) is True
        assert not step.node.issued("gcc ")

    def test_build_flow(self, tmp_path):
        package = tmp_path / "STREAM-master.zip"
        package.write_text("zip")
        versions = VersionsConfig()
        versions.test_packages.stream = str(package)
        step = make_step(step_46_stream.StreamMemoryTest, [
            ("command -v gcc", "/usr/bin/gcc\n", 0),
        ], versions)
        assert step._build_stream(HOST) is True

        compile_cmd = step.node.issued("gcc -fopenmp")[0]
        assert "-O3 -mcmodel=large" in compile_cmd
        assert "-DSTREAM_ARRAY_SIZE=100000000" in compile_cmd and "-lm" in compile_cmd
        # 只替换 STREAM_ARRAY_SIZE 后面的数字
        assert "/define[[:space:]][[:space:]]*STREAM_ARRAY_SIZE/s/[0-9][0-9]*/100000000/" in step.node.issued("sed -i")[0]
        step.ssh_manager.copy_file_to_host.assert_called_once()
        assert step.node.issued("unzip -q -o")
        assert step.node.issued("echo 100000000 > " + TOOLKIT + "/STREAM-master/stream.array_size")

    def test_missing_package(self):
        step = make_step(step_46_stream.StreamMemoryTest, [])
        step.versions.test_packages.stream = "/nonexistent/STREAM-master.zip"
        assert step._build_stream(HOST) is False
        assert "找不到 STREAM 源码包" in logged(step)

    def test_runs_on_every_node_and_reports_verdicts(self):
        step = make_step(step_46_stream.StreamMemoryTest, [])
        step._build_stream = Mock(return_value=True)
        step._run_test_on_host = Mock(return_value={"success": True, "verdict": bp.PASS, "triad_gbs": 300.0})
        result = step.execute([HOST])
        # 这是 CPU 测试，不按有没有 GPU 筛选节点
        assert not step.node.issued("nvidia-smi")
        assert result.status.name == "SUCCESS"
        assert "通过 1/1 台" in result.message and "Triad 300.0 GB/s" in result.message


# ---------------------------------------------------------------------------
# step 40 cuBLAS
# ---------------------------------------------------------------------------
CUBLAS_TOOL = "/opt/gpu-test/toolkit/cublasMatmulBench_cu12"


class TestStep40Cublas:
    def test_default_first_then_retry_with_p0(self):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, [
            ("grep 'Gflops = '", ["", "^^^^ CUDA : elapsed = 1.2 sec, Gflops = 1500.5\n"], 0),
        ])
        value = step._run_mode(HOST, "export CUDA_VISIBLE_DEVICES=0 &&", "ddd", 0, "/tmp/logs", "gpu02", CUBLAS_TOOL)

        assert value == pytest.approx(1500.5)
        first, retry = step.node.issued(CUBLAS_TOOL + " -P=")        # 只看测试命令（之前还有一次 -h 查询支持的参数）
        assert "-P=ddd" in first and "-T=5" in first and "-p=0" not in first
        assert "-T=5" in retry and "-p=0" in retry
        # 每卡的原始日志带主机名：各节点并行测试、共用一个日志目录时不会写进同一个文件
        assert "> /tmp/logs/cublas_ddd_gpu0_gpu02.log 2>&1" in first
        assert "> /tmp/logs/cublas_ddd_gpu0_retry_gpu02.log 2>&1" in retry
        assert "重试成功" in logged(step)

    def test_iteration_counts_per_mode(self):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, [])
        assert step._iterations("cublas_t_ddd") == 5
        assert step._iterations("cublas_t_sss") == 10
        assert step._iterations(None) == 200
        step.versions.test_packages.cublas_t = 50
        step.versions.test_packages.cublas_t_ddd = 7
        assert step._iterations(None) == 50
        assert step._iterations("cublas_t_ddd") == 7

    def test_node_fails_when_a_card_has_no_result(self):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, [
            ("nvidia-smi --query-gpu=count", "2\n", 0), ("mkdir -p", "", 0), ("hostname", "gpu02\n", 0),
            ("cat >", "", 0), ("tail -", "", 0),
        ])

        seen = []

        def run_mode(host, env_cmd, mode, gpu_id, log_dir, hostname, tool=None):
            seen.append(hostname)
            return 1234.5 if gpu_id == 0 else None

        step._run_mode = run_mode
        step._tools = {HOST: CUBLAS_TOOL}
        result = step._run_test_on_host(HOST)
        assert set(seen) == {"gpu02"}                                  # 每卡的原始日志用节点自己的主机名
        # 2 张卡 × 8 种精度，第二张卡全部没有结果
        assert result["success"] is False
        assert result["error"] == "8 项没有算力结果"

    def test_no_result_twice_is_reported(self):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, [("grep 'Gflops = '", "", 0)])
        # 程序加载不起来（缺库、驱动不匹配）时，带 -p=0 重试没有用
        assert step._run_mode(HOST, "env &&", "qqssq", 0, "/tmp/logs", "gpu02", CUBLAS_TOOL) is None
        assert len(step.node.issued(CUBLAS_TOOL + " -P=")) == 2
        assert "没有算力结果" in logged(step)

    def test_raw_logs_carry_the_node_hostname(self):
        """每卡的原始日志带着节点自己的主机名，与汇总文件用的是同一个，在共用的日志目录里各节点互不覆盖"""
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, [
            ("nvidia-smi --query-gpu=count", "1\n", 0), ("mkdir -p", "", 0), ("hostname", "gpu02\n", 0),
            ("grep 'Gflops = '", "^^^^ CUDA : elapsed = 1.2 sec, Gflops = 1500.5\n", 0), ("cat >", "", 0),
        ])
        step._tools = {HOST: CUBLAS_TOOL}

        assert step._run_test_on_host(HOST)["success"] is True

        names = [command.split(" > ", 1)[1].split(" 2>&1", 1)[0]
                 for command in step.node.issued(CUBLAS_TOOL + " -P=")]
        assert names and all(name.endswith("_gpu02.log") for name in names), names
        assert step.node.issued("cat > %s/cublas_gpu02.log" % RESULT)


# ---------------------------------------------------------------------------
# step 41 NCCL 单机
# ---------------------------------------------------------------------------
def nccl_rules(alltoall_output):
    return COMMON + [
        ("test -f", "exists\n", 0),
        ("test -d /usr/local/cuda/include", "valid\n", 0),
        (f"cat {RESULT}/alltoall_perf", alltoall_output, 0),
        (f"cat {RESULT}/", NCCL_ALL_REDUCE, 0),
    ]


class TestStep41Nccl:
    def test_default_runs_two_primitives_once(self):
        step = make_step(step_41_nccl_single_node.NCCLSingleNodeTest, nccl_rules(NCCL_ALL_REDUCE))
        executed = step.execute([HOST])
        tests = executed.host_results[HOST]["tests"]

        # 默认行为保持原样：all_reduce 和 alltoall 两个原语，各按默认算法跑一遍
        assert set(tests) == {"all_reduce_perf", "alltoall_perf"}
        assert executed.status.name == "SUCCESS"
        assert not step.node.issued("NCCL_ALGO")
        assert tests["all_reduce_perf"]["avg_busbw"] == pytest.approx(125.011)

    def test_config_can_add_a_ring_pass(self):
        step = make_step(step_41_nccl_single_node.NCCLSingleNodeTest, nccl_rules(NCCL_ALL_REDUCE))
        step.versions.test_packages.nccl_test_items = ["all_reduce_perf"]
        step.versions.test_packages.nccl_test_algos = ["default", "Ring"]

        step.execute([HOST])

        runs = step.node.issued("nccl-tests-master/build/all_reduce_perf -b 8")
        # 默认算法那一遍不带 NCCL_ALGO，Ring 那一遍带
        assert len(runs) == 2
        assert sum("NCCL_ALGO=Ring" in run for run in runs) == 1

    def test_errored_primitive_is_not_reported_as_success(self):
        step = make_step(step_41_nccl_single_node.NCCLSingleNodeTest, nccl_rules(NCCL_FAILED))
        step.versions.test_packages.nccl_test_items = ["alltoall_perf"]
        step.versions.test_packages.nccl_test_algos = ["default"]
        executed = step.execute([HOST])

        assert executed.status.name == "FAILED"
        assert executed.host_results[HOST]["tests"]["alltoall_perf"]["success"] is False
        assert "没有得到有效结果" in logged(step)
        assert "NCCL failure" in logged(step)


# ---------------------------------------------------------------------------
# step 42 NCCL 配对
# ---------------------------------------------------------------------------
class TestStep42Pairs:
    def test_slow_pair_and_failed_pair_are_reported(self):
        step = make_step(step_42_nccl_cardpair.NCCLCardPairTest, COMMON + [
            ("test -f", "exists\n", 0),
            ("test -d /usr/local/cuda", "valid\n", 0),
            ("pair_0,1_", NCCL_FAILED, 0),
            ("all_reduce_perf_pair_6,7_", NCCL_ALL_REDUCE.replace("125.011", "60.0"), 0),
            (f"cat {RESULT}/", NCCL_ALL_REDUCE.replace("125.011", "200.0"), 0),
        ])
        result = step._run_test_on_host(HOST)
        # 原来不管每对的结果如何都返回成功
        assert result["success"] is False
        assert result["pairs"]["0,1"]["success"] is False
        # 6,7 这一对 60 GB/s，不到最快一对 200 GB/s 的 60%
        assert result["slow_pairs"] == ["6,7"]
        assert "GPU 对 6,7" in logged(step)

    def test_all_pairs_healthy(self):
        step = make_step(step_42_nccl_cardpair.NCCLCardPairTest, COMMON + [
            ("test -f", "exists\n", 0), ("test -d /usr/local/cuda", "valid\n", 0),
            (f"cat {RESULT}/", NCCL_ALL_REDUCE, 0),
        ])
        result = step._run_test_on_host(HOST)
        assert result["success"] is True
        assert result["slow_pairs"] == []


# ---------------------------------------------------------------------------
# step 43 sysbench
# ---------------------------------------------------------------------------
SYSBENCH_RULES = COMMON + [
    ("which sysbench", "/usr/bin/sysbench\n", 0),
    ("nproc", "3\n", 0),
    ("sysbench --threads=1 ", "    events per second:  100.10,\n", 0),
    ("sysbench --threads=2 ", "    events per second:  190.20,\n", 0),
    ("sysbench --threads=3 ", "    events per second:  255.30,\n", 0),
]


class TestStep43Sysbench:
    def test_runs_until_full_cores_and_summarizes(self):
        step = make_step(step_43_sysbench.SysbenchCPUTest, SYSBENCH_RULES)
        result = step._run_test_on_host(HOST)
        assert result["success"] is True
        # 3 核的机器跑 1、2、3 三档，最后一档补满核（原来只跑到 2）
        assert [run.split("--threads=")[1].split()[0] for run in step.node.issued("sysbench --threads=")] == ["1", "2", "3"]
        assert result["summary"]["peak_eps"] == pytest.approx(255.30)
        assert result["summary"]["scaling"] == pytest.approx(2.55)
        assert "峰值 255.30 events/s" in logged(step)

    def test_configured_run_time(self):
        step = make_step(step_43_sysbench.SysbenchCPUTest, SYSBENCH_RULES)
        step.versions.test_packages.sysbench_time = 5
        step._run_test_on_host(HOST)
        assert step.node.issued("sysbench --threads=3 --time=5")[0]

    def test_no_result_is_a_failure(self):
        rules = [rule for rule in SYSBENCH_RULES if not rule[0].startswith("sysbench --threads")]
        step = make_step(step_43_sysbench.SysbenchCPUTest, rules + [("sysbench --threads=", "", 1)])
        result = step._run_test_on_host(HOST)
        assert result["success"] is False
        assert result["error"] == "没有任何线程档位得到结果"

    def test_install_plan_with_removals_is_refused(self):
        step = make_step(step_43_sysbench.SysbenchCPUTest, [
            ("apt-get -s install sysbench",
             "The following packages will be REMOVED:\n  mlnx-ofed-driver libmlnx-dev\n\n", 0),
            ("apt-get -s install", "Remv mlnx-ofed-driver [amd64]\n", 0)])
        error = step._install_sysbench(HOST)
        # 两种写法都要认：apt 的缩进列表，apt-get 的 Remv 行
        assert "拒绝安装" in error and "mlnx-ofed-driver" in error
        assert not step.node.issued("apt install -y sysbench")

    def test_install_runs_when_plan_is_clean(self):
        step = make_step(step_43_sysbench.SysbenchCPUTest, [
            ("apt-get -s install sysbench", "0 upgraded, 1 newly installed, 0 to remove\n", 0)])
        assert step._install_sysbench(HOST) is None
        assert step.node.issued("apt install -y sysbench")


# ---------------------------------------------------------------------------
# step 44 GPU Burn
# ---------------------------------------------------------------------------
GPUBURN_RULES = COMMON + [
    (f"cat {RESULT}/gpuburn_", GPUBURN_OK, 0),
    ("test -f", "exists\n", 0),
    ("--version | grep release", "13.0\n", 0),
]


class TestStep44Gpuburn:
    def test_default_runs_only_tensor_core(self):
        step = make_step(step_44_gpuburn.GPUBurnTest, GPUBURN_RULES)
        result = step._run_test_on_host(HOST)
        runs = step.node.issued("./gpu_burn")
        assert len(runs) == 1 and "./gpu_burn -tc " in runs[0]

    def test_three_modes_each_cleaned_up(self):
        step = make_step(step_44_gpuburn.GPUBurnTest, GPUBURN_RULES)
        step.versions.test_packages.gpuburn_modes = ["dp", "sp", "tc"]
        result = step._run_test_on_host(HOST)
        runs = step.node.issued("./gpu_burn")
        assert len(runs) == 3
        assert any("./gpu_burn -d " in run for run in runs)       # 双精度
        assert any("./gpu_burn  " in run for run in runs)         # 单精度：不带档位参数
        assert any("./gpu_burn -tc " in run for run in runs)      # Tensor Core
        # 每跑完一档清一次残留进程；按进程名精确匹配，不用 -f
        assert len(step.node.issued("pkill -9 -x gpu_burn")) == 3
        assert not step.node.issued("pkill -9 -f")
        # 样本里第 4 张卡算力偏低：三档都是告警，不算失败
        assert result["success"] is True
        assert {mode: data["verdict"] for mode, data in result["modes"].items()} == {"dp": bp.WARN, "sp": bp.WARN, "tc": bp.WARN}
        assert "GPU 3" in logged(step)

    def test_configured_modes(self):
        step = make_step(step_44_gpuburn.GPUBurnTest, GPUBURN_RULES)
        assert step._test_modes() == [("tc", "-tc")]
        step.versions.test_packages.gpuburn_modes = ["dp", "sp", "tc"]
        assert step._test_modes() == [("dp", "-d"), ("sp", ""), ("tc", "-tc")]
        step.versions.test_packages.gpuburn_modes = ["fp8"]
        with pytest.raises(ValueError):
            step._test_modes()

    def test_faulty_card_fails_the_node(self):
        faulty = ("50.0%  proc'd: 450 (33000 Gflop/s) - 450 (32900 Gflop/s)   errors: 0 - 0   temps: 95 C - 70 C\n"
                  "done\n\nTested 2 GPUs:\n\tGPU 0: FAULTY\n\tGPU 1: OK\n")
        rules = [rule for rule in GPUBURN_RULES if "gpuburn_" not in rule[0]] + [(f"cat {RESULT}/gpuburn_", faulty, 0)]
        step = make_step(step_44_gpuburn.GPUBurnTest, rules)
        step.versions.test_packages.gpuburn_modes = ["tc"]
        result = step._run_test_on_host(HOST)
        assert result["success"] is False
        assert result["error"] == "未通过的档位: tc"
        assert "GPU 0（FAULTY）" in logged(step)


# ---------------------------------------------------------------------------
# step 45 NCCL 多节点
# ---------------------------------------------------------------------------
class TestStep45MultiNode:
    def test_default_primitives(self):
        step = make_step(step_45_nccl_multinode.NCCLMultiNodeTest, [])
        assert step._test_items() == step_45_nccl_multinode.NCCLMultiNodeTest.DEFAULT_TEST_ITEMS
        step.versions.test_packages.nccl_multi_test_items = ["all_reduce_perf"]
        assert step._test_items() == ["all_reduce_perf"]

    def test_missing_peermem_is_reported_as_a_configuration_problem(self):
        step = make_step(step_45_nccl_multinode.NCCLMultiNodeTest, [("lsmod", "missing\n", 0)])
        assert step._check_peermem([HOST]) == [HOST]
        assert "nvidia-peermem" in logged(step) and "配置问题" in logged(step)

    def test_peermem_loaded(self):
        step = make_step(step_45_nccl_multinode.NCCLMultiNodeTest, [("lsmod", "loaded\n", 0)])
        assert step._check_peermem([HOST]) == []


# ---------------------------------------------------------------------------
# 所有测试步骤：工具装过也要每次都测（2026-12-22）
# ---------------------------------------------------------------------------
TEST_STEP_CLASSES = [
    step_40_cublas_bench.CUBLASBenchmark,
    step_41_nccl_single_node.NCCLSingleNodeTest,
    step_42_nccl_cardpair.NCCLCardPairTest,
    step_43_sysbench.SysbenchCPUTest,
    step_44_gpuburn.GPUBurnTest,
    step_45_nccl_multinode.NCCLMultiNodeTest,
    step_46_stream.StreamMemoryTest,
]


def fresh_logger():
    # 绕过单例和文件日志：这里只关心阶段/步骤的登记
    logger = object.__new__(DeployLogger)
    logger.phases = {}
    logger.current_phase = None
    logger.info = Mock()
    logger.warning = Mock()
    logger.save_progress_report = Mock()
    logger.generate_html_report = Mock()
    return logger


def make_fake_step(step_id, status, logger):
    # 走真实的 BaseStep.run()（含向日志器登记步骤），只有 execute 换成给定状态的假结果
    ran = Mock(side_effect=lambda hosts: StepResult(step_id=step_id, step_name="测试", status=status, message="done"))
    cls = type("FakeStep" + step_id, (BaseStep,), {"step_id": step_id, "step_name": "测试",
                                                   "execute": lambda self, hosts: ran(hosts)})
    step = cls(config=None, ssh_manager=None, batch_executor=None, logger=logger, versions=None)
    step.ran = ran
    return step


def make_deploy(step_results):
    # step_results: {步骤 ID: 该步骤 execute() 的返回状态}
    with patch.object(GPUClusterDeploy, "__init__", return_value=None):
        deploy = GPUClusterDeploy()
    deploy.logger = fresh_logger()
    deploy.versions = VersionsConfig()
    deploy.load_config = Mock(return_value=True)
    deploy.init_ssh = Mock(return_value=True)
    deploy.check_connectivity = Mock(return_value=True)
    deploy.config = Mock()
    deploy.config.get_all_ips = Mock(return_value=[HOST])
    deploy.register_step = Mock()
    deploy.batch_executor = None
    deploy.ssh_manager = Mock()

    deploy.steps = {step_id: make_fake_step(step_id, status, deploy.logger)
                    for step_id, status in step_results.items()}
    return deploy


class TestTestStepsAlwaysRun:
    @pytest.mark.parametrize("step_cls", TEST_STEP_CLASSES, ids=lambda cls: cls.step_id)
    def test_runs_even_when_the_tool_is_already_installed(self, step_cls):
        # 40 / 42 / 43 曾用"测试工具是否存在"当 is_configured，工具装过一次之后整步被跳过
        step = make_step(step_cls, [])
        step.is_configured = Mock(return_value=(True, "测试工具已存在"))
        step.execute = Mock(return_value=StepResult(step_id=step.step_id, step_name=step.step_name,
                                                    status=StepStatus.SUCCESS, message="ok"))
        step.post_check = Mock(return_value=True)

        result = step.run([HOST])

        assert result.status.name == "SUCCESS"
        step.execute.assert_called_once_with([HOST])
        step.is_configured.assert_not_called()

    def test_sysbench_already_installed_still_tests(self):
        # 现场原样：which sysbench 能找到，以前走到这里就报"已配置，跳过"
        step = make_step(step_43_sysbench.SysbenchCPUTest, SYSBENCH_RULES)

        result = step.run([HOST])

        assert result.status.name == "SUCCESS"
        assert step.node.issued("sysbench --threads=")
        assert not step.node.issued("apt install")


class TestExplicitStepsPhase:
    def test_steps_are_recorded_in_a_phase(self):
        # --step 指定步骤以前不归任何阶段：每步告警"没有关联的阶段"，报告里也没有这些步骤
        deploy = make_deploy({"43": StepStatus.SUCCESS})

        assert deploy.run(steps=["43"]) is True

        phase = deploy.logger.phases[GPUClusterDeploy.EXPLICIT_STEPS_PHASE]
        assert phase.status == "completed"
        assert phase.steps["43"].status == "success" and phase.steps["43"].message == "done"
        assert deploy.steps["43"].ran.called
        assert not [c for c in deploy.logger.warning.call_args_list if "没有关联的阶段" in str(c)]

    def test_stops_at_the_first_failed_step(self):
        deploy = make_deploy({"43": StepStatus.FAILED, "44": StepStatus.SUCCESS})

        assert deploy.run(steps=["43", "44"]) is False

        phase = deploy.logger.phases[GPUClusterDeploy.EXPLICIT_STEPS_PHASE]
        assert phase.status == "failed" and phase.steps["43"].status == "failed"
        assert not deploy.steps["44"].ran.called


class TestPhaseLayout:
    """阶段里步骤的排列由 run_phase 中的 phase_steps 一张表定义。

    2026-12-29 调整：0a / 0b / 0c 归入阶段 2 的最前面，12 / 13 从阶段 4 移到阶段 3 的末尾，
    性能测试（40 到 46）归入新建的阶段 8，输出报告（47）归入新建的阶段 9。
    """

    def setup_method(self):
        self.source = inspect.getsource(GPUClusterDeploy.run_phase)

    def test_check_steps_open_phase_2(self):
        assert '2: ["0a", "0b", "0c", "02", "02b", "03", "04"]' in self.source

    def test_cpu_and_limits_are_in_phase_3_and_phase_4_only_creates_the_user(self):
        assert '3: ["05", "06", "07", "08", "15", "16", "17", "18", "19", "35", "12", "13"]' in self.source
        assert '4: ["10"]' in self.source

    def test_performance_tests_and_report_have_their_own_phases(self):
        assert '8: ["40", "41", "42", "43", "44", "45", "46"]' in self.source
        assert '9: ["47"]' in self.source

    def test_full_deployment_does_not_include_them(self):
        """性能测试一次要几十分钟、会把 GPU 跑满，不能被默认流程带上"""
        assert "range(0, 7)" in inspect.getsource(GPUClusterDeploy.run)

    def test_registration_phase_of_explicit_steps_is_not_a_real_phase(self):
        """--step 的登记阶段不能和任何实际阶段同号，否则 --step 的记录会和真实阶段混在一起"""
        real_phases = {int(number) for number in re.findall(r"^\s+(\d+): \[", self.source, re.MULTILINE)}
        assert real_phases == set(range(0, 10))
        assert GPUClusterDeploy.EXPLICIT_STEPS_PHASE not in real_phases
        assert set(GPUClusterDeploy.PHASE_NAMES) == real_phases    # 日志里显示的是阶段名称

    def test_every_step_in_a_phase_exists(self):
        """阶段表里写错 ID（比如 "0"）时，这一步在整个部署里就凭空消失"""
        from src.steps import STEP_MAP

        ids = []
        for line in self.source.splitlines():
            if re.match(r"^\s+\d+: \[", line):
                ids.extend(re.findall(r'"([0-9][0-9a-z]*)"', line.split("#")[0]))
        missing = [step_id for step_id in ids if step_id not in STEP_MAP]
        assert missing == [] and "40" in ids and "12" in ids and "0a" in ids
        assert len(ids) == len(set(ids)), "同一个步骤出现在了两个阶段里"


# ---------------------------------------------------------------------------
# step 40 cuBLAS：预编译程序按 CUDA 主版本各有一个，按节点上的 CUDA 版本选用（2026-12-23）
# ---------------------------------------------------------------------------
CUDA13_RULES = [
    ("nvidia-smi --query-gpu=name", "NVIDIA A100-SXM4-80GB\n", 0),
    ("nvidia-smi --query-gpu=count", "8\n", 0),
    ("mkdir -p", "", 0), ("hostname", "gpu02\n", 0), ("cat >", "", 0),
]


def use_tool(step, tmp_path, config_key, name, content=b"x"):
    """在控制机上放一个假的程序文件，并让配置指向它"""
    path = tmp_path / name
    path.write_bytes(content)
    setattr(step.versions.test_packages, config_key, str(path))
    return path


def node_rules(majors, ldd="", warmup_help="0"):
    """节点上有哪些主版本的 cuBLAS、程序加载时缺不缺库、程序支不支持 -W"""
    return CUDA13_RULES + [
        ("libcublasLt.so.[0-9]*", majors + "\n", 0),
        ("stat -c %s", "1\n", 0),                 # 节点上的程序和本地文件一样大（本地是 1 个字节），不用再上传
        ("ldd", ldd, 0),
        ("ldconfig -p", "", 0), ("find /usr/local", "", 0),
        ("-h 2>&1", warmup_help + "\n", 0),
        ("grep 'Gflops = '", "^^^^ CUDA : elapsed = 2.0 sec, Gflops = 296000.0\n", 0),
    ]


class TestStep40ToolBuilds:
    def test_a_cuda13_node_uses_the_cuda13_build(self, tmp_path):
        # 节点上只有 CUDA 13 的库：用 CUDA 13 版本的程序，不再需要补 CUDA 12 的运行库
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules("13", warmup_help="1"))
        use_tool(step, tmp_path, "cublas_bench_cuda13", "cu13")
        use_tool(step, tmp_path, "cublas_bench", "cu12")

        result = step.execute([HOST])

        assert result.status.name == "SUCCESS"
        commands = step.node.issued("-P=")
        assert len(commands) == 8 * 7                              # 8 张卡 × 7 种精度（A100 不测 FP8）
        assert all("cublasMatmulBench_cu13 " in command for command in commands)
        assert " -W=20 " in commands[0] and " -p=0" not in commands[0]     # 新程序支持 -W：先预热 20 次
        assert not step.node.issued("tar -xzf") and not step.ssh_manager.copy_file_to_host.called
        # 库路径里有本机 CUDA 的 lib64（新程序依赖 libcublasLt.so.13）
        assert "/usr/local/cuda/lib64:$LD_LIBRARY_PATH" in step.node.issued("cublasMatmulBench_cu13 -P=")[0]

    def test_a_cuda12_node_uses_the_cuda12_build(self, tmp_path):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules("12"))
        use_tool(step, tmp_path, "cublas_bench_cuda13", "cu13")
        use_tool(step, tmp_path, "cublas_bench", "cu12")

        result = step.execute([HOST])

        assert result.status.name == "SUCCESS"
        commands = step.node.issued("-P=")
        assert all("cublasMatmulBench_cu12 " in command for command in commands)
        assert "-W=" not in commands[0]                             # 老程序没有 -W 参数

    def test_warmup_count_is_configurable(self, tmp_path):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules("13", warmup_help="1"))
        use_tool(step, tmp_path, "cublas_bench_cuda13", "cu13")
        step.versions.test_packages.cublas_warmup = 5
        step.execute([HOST])
        assert " -W=5 " in step.node.issued("-P=")[0]

    def test_falls_back_to_the_cuda12_build_with_runtime_libraries(self, tmp_path):
        # 控制机上没有 CUDA 13 版本的程序：在 CUDA 13 的节点上只能用 CUDA 12 版本的，并把缺的运行库补上
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules(
            "13", ldd=["libcublasLt.so.12\n", "libcublasLt.so.12\n", ""]) + [("tar -xzf", "", 0)])
        use_tool(step, tmp_path, "cublas_bench", "cu12")
        use_tool(step, tmp_path, "cublas_cuda12_compat", "compat.tar.gz", b"not really a tarball")

        result = step.execute([HOST])

        assert result.status.name == "SUCCESS"
        assert step.node.issued("tar -xzf")
        assert all("cublasMatmulBench_cu12 " in command for command in step.node.issued("-P="))
        assert step.ssh_manager.copy_file_to_host.call_args.kwargs["remote_path"] == \
            "/opt/gpu-test/toolkit/cuda12_compat/cuda12_compat-libs.tar.gz"

    def test_when_nothing_can_run_the_reason_is_given_before_testing(self, tmp_path):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules("13"))

        result = step.execute([HOST])

        assert result.status.name == "FAILED"
        assert "cublasMatmulBench_cu13" in result.message and "cublasMatmulBench_cu12" in result.message
        assert not step.node.issued("-P=")                          # 不对 8 张卡 × 7 种精度逐个重试

    def test_missing_runtime_library_without_the_package(self, tmp_path):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules("13", ldd="libcublasLt.so.12\n"))
        use_tool(step, tmp_path, "cublas_bench", "cu12")
        step.versions.test_packages.cublas_cuda12_compat = str(tmp_path / "cuda12_compat-libs.tar.gz")

        result = step.execute([HOST])

        assert result.status.name == "FAILED"
        assert "libcublasLt.so.12" in result.message and "cuda12_compat-libs.tar.gz" in result.message

    def test_existing_library_on_the_node_is_linked(self, tmp_path):
        step = make_step(step_40_cublas_bench.CUBLASBenchmark, node_rules(
            "13", ldd=["libcublasLt.so.12\n", ""]) + [("ln -sf", "", 0)])
        use_tool(step, tmp_path, "cublas_bench", "cu12")
        step.node.rules.insert(len(CUDA13_RULES) + 2, ("find /usr/local", "/opt/cuda-12.8/lib64/libcublasLt.so.12\n", 0))

        tool, problem = step._prepare_tool(HOST)

        assert problem is None and tool.endswith("cublasMatmulBench_cu12")
        assert step.node.issued("ln -sf '/opt/cuda-12.8/lib64/libcublasLt.so.12'")
        assert not step.ssh_manager.copy_file_to_host.called


# ---------------------------------------------------------------------------
# step 47 性能测试报告
# ---------------------------------------------------------------------------
class TestStep47Report:
    def test_collects_results_and_writes_the_report(self, tmp_path):
        step = make_step(step_47_report.PerfReport, [
            ("hostname", "gpu02\n", 0), ("mkdir -p", "", 0),
            ("find ", "/opt/gpu-test/result/sysbench_gpu02.log\t120\n", 0),
            ("cat /opt/gpu-test/result/sysbench_gpu02.log",
             "峰值 events/s: 10.00（2 线程） | 满核 events/s: 10.00 | 线程扩展比: 2.00\n"
             "线程数: 1 |     events per second:    5.00,\n线程数: 2 |     events per second:   10.00,\n", 0),
        ])
        step.report_dir = str(tmp_path / "report")

        result = step.execute([HOST])

        assert result.status.name == "SUCCESS" and "1 台节点" in result.message
        files = os.listdir(str(tmp_path / "report"))
        assert sum(name.endswith(".md") for name in files) == 1
        assert sum(name.endswith(".html") for name in files) == 1
        assert sum(name.endswith(".tar.gz") for name in files) == 1 and sum(name.endswith(".md5") for name in files) == 1
        markdown = open(result.details["markdown"], encoding="utf-8").read()
        assert "sysbench" in markdown and "未采集" in markdown        # 其余测试这次没有运行
        assert os.path.isfile(result.details["bundle"])            # 原始数据的压缩包

    def test_collect_skips_result_files_of_other_hostnames(self, tmp_path):
        # 结果目录是多台节点共用的，节点改过主机名后旧的 result 文件还留在里面：这些文件不采集
        step = make_step(step_47_report.PerfReport, [
            ("hostname", "gpu02\n", 0), ("mkdir -p", "", 0),
            ("find ", "/opt/gpu-test/result/gpuburn_tc_old-host.log\t6504409\n"
                     "/opt/gpu-test/result/gpuburn_tc_gpu02.log\t4000\n", 0),
            ("cat /opt/gpu-test/result/gpuburn_tc_gpu02.log", "GPU 0: OK\n", 0),
        ])

        info = collect.collect_node(step, HOST, str(tmp_path))

        assert info["other_host_files"] == ["gpuburn_tc_old-host.log"]
        assert [item["name"] for item in info["result_files"]] == ["gpuburn_tc_gpu02.log"]
        assert not step.node.issued("cat /opt/gpu-test/result/gpuburn_tc_old-host.log")
        assert os.listdir(os.path.join(str(tmp_path), "gpu02", "result")) == ["gpuburn_tc_gpu02.log"]

    def test_all_nodes_failing_to_collect_is_a_failure(self, tmp_path):
        step = make_step(step_47_report.PerfReport, [("hostname", None, 0)])
        step.node.run = lambda command: (_ for _ in ()).throw(RuntimeError("无法建立SSH连接: x"))
        step.report_dir = str(tmp_path)

        result = step.execute([HOST])

        assert result.status.name == "FAILED" and "采集失败" in result.message
        assert not os.listdir(str(tmp_path))

    @staticmethod
    def single_node_rules():
        return [
            ("hostname", "gpu02\n", 0), ("mkdir -p", "", 0),
            ("find ", "/opt/gpu-test/result/sysbench_gpu02.log\t60\n", 0),
            ("cat /opt/gpu-test/result/sysbench_gpu02.log", "线程数: 1 | events per second: 1.00,\n", 0),
        ]

    def test_customer_audience_that_does_not_apply_keeps_the_raw_data(self, tmp_path):
        # 客户口径用不了时（这台假节点没有显卡信息）不生成报告，但采集到的原始数据照样打包留档，可以换口径重新生成
        versions = VersionsConfig()
        versions.test_packages.report_audience = "customer"
        step = make_step(step_47_report.PerfReport, self.single_node_rules(), versions=versions)
        step.report_dir = str(tmp_path / "report")

        result = step.execute([HOST])

        assert result.status.name == "FAILED" and result.message.startswith("没有生成报告")
        files = os.listdir(str(tmp_path / "report"))
        assert sum(name.endswith(".tar.gz") for name in files) == 1
        assert not [name for name in files if name.endswith((".md", ".html"))]

    def test_customer_report_is_given_the_configured_reference_data(self, tmp_path):
        versions = VersionsConfig()
        versions.test_packages.report_audience = "customer"
        versions.test_packages.report_baseline = [str(tmp_path / "bundle_02"), str(tmp_path / "bundle_23")]
        step = make_step(step_47_report.PerfReport, self.single_node_rules(), versions=versions)
        step.report_dir = str(tmp_path / "report")
        report = {"markdown": "m", "html": "h", "nodes": []}

        with patch.object(step_47_report.render, "build", return_value=report) as build:
            result = step.execute([HOST])

        assert result.status.name == "SUCCESS"
        assert build.call_args.kwargs["audience"] == "customer"
        assert build.call_args.kwargs["baseline"] == [str(tmp_path / "bundle_02"), str(tmp_path / "bundle_23")]

