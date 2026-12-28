"""
性能测试报告（步骤 47）的测试：理论值、硬件信息解析、逐项对比、排版、离线输入、客户口径

样本按一台 8 卡 A100（NVLink）、双路 EPYC 7763 的节点构造，数值来自现场日志。
"""

import json
import os
import re
import tarfile

import pytest

from src.config_loader import ConfigLoader
from src.report import analyze, collect, customer, hardware, render, theory
from tests.test_bench_parsers import NCCL_ALL_REDUCE

HOSTNAME = "gpu02"

LSCPU = """Architecture:             x86_64
CPU(s):                   128
  On-line CPU(s) list:      0-127
Model name:             AMD EPYC 7763 64-Core Processor
Thread(s) per core:   1
Core(s) per socket:   64
Socket(s):             2
NUMA node(s):           2
"""

IBSTAT = """CA 'mlx5_0'
	CA type: MT4123
	Firmware version: 20.43.8016
	Port 1:
		State: Active
		Physical state: LinkUp
		Rate: 200
		Link layer: InfiniBand
CA 'mlx5_1'
	CA type: MT4123
	Port 1:
		State: Down
		Physical state: Disabled
		Rate: 200
		Link layer: InfiniBand
CA 'mlx5_bond_0'
	CA type: MT4117
	Port 1:
		State: Active
		Rate: 25
		Link layer: Ethernet
"""

RAW = {
    "lscpu": LSCPU,
    "memory": ("               total        used        free      shared  buff/cache   available\n"
               "Mem:     2199023255552  33030000640 2062498799616     122638336   4122148864 2154632036352\n"),
    "gpu_list": "".join("GPU %d: NVIDIA A100-SXM4-80GB (UUID: GPU-x%d)\n" % (i, i) for i in range(8)),
    "rdma": IBSTAT,
}
SYSBENCH = ("峰值 events/s: 3800.00（4 线程） | 满核 events/s: 3800.00 | 线程扩展比: 3.80\n"
            "线程数: 1 |     events per second:   1000.10,\n"
            "线程数: 2 |     events per second:   1950.20,\n"
            "线程数: 4 |     events per second:   3800.00,\n")
STREAM_SUMMARY = "STREAM Rates GB/s: Copy=188.7 Scale=97.8 Add=249.6 Triad=237.8\nSTREAM Threads: 128\n"
# 2026-12-23 实机日志的结果表：报告带宽按最快一次算，而各次的耗时相差好几倍
STREAM_RAW = """-------------------------------------------------------------
Function    Best Rate MB/s  Avg time     Min time     Max time
Copy:          188746.6     0.039701     0.008477     0.060433
Scale:          97799.2     0.029649     0.016360     0.048545
Add:           249611.4     0.034949     0.009615     0.068455
Triad:         237789.2     0.027192     0.010093     0.044130
-------------------------------------------------------------
Solution Validates: avg error less than 1.000000e-13 on all three arrays
"""
# 各次耗时接近、Scale 与 Copy 接近的一次正常运行
STREAM_RAW_STABLE = """-------------------------------------------------------------
Function    Best Rate MB/s  Avg time     Min time     Max time
Copy:          230000.0     0.007081     0.006957     0.007207
Scale:         228000.0     0.007102     0.007018     0.007195
Add:           250000.0     0.009712     0.009600     0.009865
Triad:         248000.0     0.009781     0.009677     0.009902
-------------------------------------------------------------
Solution Validates: avg error less than 1.000000e-13 on all three arrays
"""


def dimm_text(locators, size="64 GB", type_="DDR4", running=2933, rated=3200):
    # 按 dmidecode -t memory 的块结构生成内存条清单（GIGABYTE G492 的命名：DIMM_P0_A0）
    return "".join(
        "Memory Device\n\tSize: %s\n\tLocator: %s\n\tBank Locator: BANK 0\n\tType: %s\n"
        "\tSpeed: %d MT/s\n\tConfigured Memory Speed: %d MT/s\n\n" % (size, name, type_, rated, running)
        for name in locators)


REAL_DIMMS = dimm_text(["DIMM_P%d_%s%d" % (cpu, letter, slot) for cpu, letters in ((0, "ABCDEFGH"), (1, "IJKLMNOP"))
                        for letter in letters for slot in (0, 1)])


def gpuburn_text(values, temp=65):
    progress = ("100.0%  proc'd: " + " - ".join("100 (%d Gflop/s)" % v for v in values)
                + "   errors: " + " - ".join("0" for _ in values)
                + "   temps: " + " - ".join("%d C" % temp for _ in values))
    return progress + "\r\n\ndone\n\nTested 8 GPUs:\n" + "".join("\tGPU %d: OK\n" % i for i in range(len(values)))


def logs(gpuburn=gpuburn_text([142000 + 500 * i for i in range(8)])):
    return {
        "all_reduce_perf_gpu02.log": NCCL_ALL_REDUCE,
        "gpuburn_tc_gpu02.log": gpuburn,
        "stream_summary_gpu02.log": STREAM_SUMMARY,
        "sysbench_gpu02.log": SYSBENCH,
        "cublas_ddd_gpu0.log": ("cublasMatmulBench: error while loading shared libraries: libcublasLt.so.12:"
                                " cannot open shared object file: No such file or directory\n"),
    }


def row(result, fragment):
    return next(r for r in result["rows"] if fragment in r["item"])


class TestTheory:
    def test_a100(self):
        profile = theory.match_profile("NVIDIA A100-SXM4-80GB")
        link = theory.link_theory(profile)
        assert link == {"type": "NVLink", "uni_gbs": 300.0, "basis": "NVLink 每卡 600 GB/s（双向合计）÷ 2"}
        assert theory.nccl_theory("all_reduce_perf", link, 8)["value"] == 300.0
        assert theory.nccl_theory("alltoall_perf", link, 8) == {
            "metric": "algbw", "value": 342.9, "formula": "单向带宽 × 8/(8-1)：NVLink 每卡 600 GB/s（双向合计）÷ 2"}
        assert theory.gpuburn_theory(profile, "tc") == (156.0, "TF32 Tensor Core 稠密算力峰值")
        # FP64 矩阵乘走 FP64 Tensor Core：A100 的峰值是 19.5，不是向量峰值 9.7（实测 ddd 约 19.4 TFLOPS）
        assert theory.gpuburn_theory(profile, "dp") == (19.5, "FP64 Tensor Core 稠密算力峰值")
        assert theory.cublas_theory(profile, "ddd") == (19.5, "FP64 Tensor Core 稠密算力峰值")
        assert "qqssq" not in profile["cublas_modes"]            # Ampere 没有 FP8 Tensor Core
        assert theory.cublas_theory(profile, "tst") == (312.0, "BF16 Tensor Core 稠密算力峰值")
        assert theory.cublas_theory(profile, "hsh")[0] is None     # 变体没有厂商峰值，只记录
        assert profile["req"]["nccl_allreduce_busbw_gbs"] == 230
        # 没有 FP64 Tensor Core 的显卡（RTX 等）仍按向量峰值
        rtx = theory.match_profile("NVIDIA RTX 4090")
        assert theory.cublas_theory(rtx, "ddd") == (1.29, "FP64 向量算力峰值")
        assert theory.cublas_theory(None, "ddd") == (None, "FP64 没有厂商峰值数据")

    def test_memory_slower_than_rated_is_not_always_a_fault(self):
        # EPYC 7003 每条通道插 2 根时平台规格就是 2933：这是正常值，不能在报告里写成"降频运行"
        node = {"cpu_model": "AMD EPYC 7763 64-Core Processor", "mem_speed_mtps": 2933, "mem_rated_mtps": 3200,
                "dimm_count": 32, "dimm_channels": 16}
        assert theory.memory_speed_note(node) == "（内存条标称 3200 MT/s；每条通道插 2 根时按平台规格运行在 2933 MT/s）"
        assert theory.memory_speed_note(dict(node, mem_speed_mtps=2666)) == "（标称 3200 MT/s，当前运行频率低于标称值，原因待查）"
        assert theory.memory_speed_note(dict(node, mem_speed_mtps=3200)) == ""
        # 1 根/通道应该跑到 3200；没有查过文档的平台不替它下结论
        assert "原因待查" in theory.memory_speed_note(dict(node, dimm_count=16))
        assert "原因待查" in theory.memory_speed_note(dict(node, cpu_model="Intel Xeon Gold 6248R"))

    def test_matching_order_and_pcie_cards(self):
        assert theory.match_profile("NVIDIA H200").get("key") == "h200"      # H20 是 H200 的一部分，先比 H200
        assert theory.match_profile("NVIDIA H20").get("key") == "h20"
        assert theory.match_profile("Tesla V100") is None
        assert theory.link_theory(theory.match_profile("NVIDIA RTX 4090"))["uni_gbs"] == 31.5
        # 名称带 PCIe 的机型没有 NVLink；实测拓扑里没有 NVLink 时也按 PCIe 算
        assert theory.link_theory(theory.match_profile("NVIDIA A100-PCIe-40GB"))["type"] == "PCIe"
        assert theory.link_theory(theory.match_profile("NVIDIA A100"), has_nvlink=False)["uni_gbs"] == 31.5
        assert theory.link_theory(None)["uni_gbs"] is None
        assert theory.pcie_uni_gbs("Gen3 x16") is None                    # 没有收录的代数不推算

    def test_memory_theory_uses_best_available_source(self):
        cpu = {"cpu_model": "AMD EPYC 7763 64-Core Processor", "sockets": 2}
        estimated = theory.memory_theory(cpu)
        assert estimated["theory_gbs"] == 409.6 and estimated["estimated"] is True
        detected = theory.memory_theory(dict(cpu, dimm_count=32, dimm_channels=16, mem_speed_mtps=3200, mem_type="DDR4"))
        assert detected["theory_gbs"] == 409.6 and detected["estimated"] is False
        assert "通道数 16（取自节点上" in detected["source"] and "运行频率 3200 MT/s（取自节点上" in detected["source"]
        # 只插了一半通道：按实际内存条数算
        partial = theory.memory_theory(dict(cpu, dimm_count=8, dimm_channels=16, mem_speed_mtps=3200))
        assert partial["channels"] == 8 and partial["theory_gbs"] == 204.8
        configured = theory.memory_theory({"cpu_model": "unknown"}, {"stream_channels": 16, "stream_mtps": 4400})
        assert configured["theory_gbs"] == 563.2 and "按配置" in configured["source"]
        assert theory.memory_theory({})["theory_gbs"] is None

    @pytest.mark.parametrize("cpu, platform", [
        ("AMD EPYC 9654 96-Core Processor", "Genoa"), ("AMD EPYC 9755 256-Core Processor", "Turin"),
        ("Intel(R) Xeon(R) Gold 6330 CPU @ 2.00GHz", "第 3 代"), ("Intel(R) Xeon(R) Silver 4114", "第 1 代"),
        ("Intel(R) Xeon(R) Platinum 8480CL", "第 4 代"), ("Intel Xeon E5-2680 v4", "E5 v4"),
    ])
    def test_cpu_platforms(self, cpu, platform):
        assert platform in theory.memory_platform(cpu)["platform"]

    def test_sysbench_scaling(self):
        assert theory.sysbench_scaling(128, 3983.87, 465089.87) == 91.2
        assert theory.sysbench_scaling(128, None, 465089.87) is None


class TestHardware:
    def test_parse_all(self):
        info = hardware.parse_hardware(RAW)
        assert info["cpu_model"] == "AMD EPYC 7763 64-Core Processor" and info["physical_cores"] == 128
        assert info["memory_total_gb"] == 2048 and info["gpu_count"] == 8 and info["gpu_name"] == "NVIDIA A100-SXM4-80GB"
        assert info["infiniband"] == {"count": 2, "models": ["MT4123"], "rate_gbps": 200, "active": 1}
        assert info["ethernet"]["count"] == 1 and info["ethernet"]["rate_gbps"] == 25

    def test_gpu_query_topo_and_nvlink(self):
        query = hardware.parse_gpu_query("0, NVIDIA H100-SXM5-80GB, 550.54.15, 9.0, 81559 MiB, 700.0 W, 1980 MHz, 5, 16\n"
                                         "1, NVIDIA H100-SXM5-80GB, 550.54.15, 9.0, 81559 MiB, 700.0 W, 1980 MHz, 5, 16\n")
        assert query["gpu_count"] == 2 and query["gpus"][0]["memory_total_gb"] == 79.6
        topo = ("      GPU0    GPU1    NIC0    CPU Affinity\n"
                "GPU0   X       NV18    NODE    0-25\n"
                "GPU1   NV18    X       NODE    0-25\n")
        assert hardware.parse_gpu_topo(topo)["links_between_any_two"] == 18
        assert hardware.parse_nvlink_status("GPU 0: NVLink0, Connected, Peer Gpu: 1\nGPU 0: NVLink1, Connected\n"
                                            "GPU 1: NVLink0, Connected\n") == {
            "links_per_gpu": 1, "links_connected": {0: 2, 1: 1}, "nvlink_speed_gbs": None}
        assert hardware.parse_nvlink_caps("Link 0: 25 GB/s\nLink 1: 25 GB/s\n")["nvlink_speed_gbs"] == 25.0

    def test_channel_names_without_the_word_channel(self):
        # 2026-12-23 GIGABYTE G492-ZD2（A100）的真实输出：DIMM_P0_A0 … DIMM_P1_P1，没有 Channel 字样
        from src.utils.bench_parsers import parse_dmidecode_memory
        parsed = parse_dmidecode_memory(REAL_DIMMS)
        assert parsed == {"dimms": 32, "mem_type": "DDR4", "mtps": 2933, "cpu_channels": 16, "channels": parsed["channels"]}
        assert len(parsed["channels"]) == 16

    def test_other_dimm_naming_styles(self):
        from src.utils.bench_parsers import parse_dmidecode_memory
        # 两路用同样的通道字母，靠 CPU 编号区分
        two_sockets = [f"CPU{cpu}_DIMM_{letter}{slot}" for cpu in (0, 1) for letter in "ABCDEFGH" for slot in (1, 2)]
        assert parse_dmidecode_memory(dimm_text(two_sockets))["cpu_channels"] == 16
        # A1~A16 按序号编号、DIMM1~DIMM32 不分通道：命名里没有通道信息，不能乱猜
        for names in ([f"A{i}" for i in range(1, 17)], [f"DIMM{i}" for i in range(1, 33)]):
            assert parse_dmidecode_memory(dimm_text(names))["cpu_channels"] is None, names[:2]

    def test_memory_running_below_rated_speed_is_used_for_theory(self):
        # 通道数认不出来时，也不能用"平台最高速率"盖掉节点上读到的实际运行频率（2026-12-23）
        hw = {"cpu_model": "AMD EPYC 7763 64-Core Processor", "sockets": 2, "dimm_count": 32, "mem_speed_mtps": 2933}
        result = theory.memory_theory(hw)
        assert result["theory_gbs"] == 375.4 and result["estimated"] is True and "2933" in result["source"]
        full = dict(hw, dimm_channels=16)
        assert theory.memory_theory(full)["theory_gbs"] == 375.4 and theory.memory_theory(full)["estimated"] is False

    def test_nvlink_output_of_driver_580(self):
        text = ("GPU 0: NVIDIA A100-SXM4-80GB (UUID: GPU-3e1e)\n" + "".join("\t Link %d: 25 GB/s\n" % i for i in range(12))
                + "GPU 1: NVIDIA A100-SXM4-80GB (UUID: GPU-a41f)\n" + "".join("\t Link %d: 25 GB/s\n" % i for i in range(11))
                + "\t Link 11: <inactive>\n")
        assert hardware.parse_nvlink_status(text) == {
            "links_connected": {0: 12, 1: 11}, "links_per_gpu": 11, "nvlink_speed_gbs": 25.0}
        a100 = theory.match_profile("NVIDIA A100-SXM4-80GB")
        assert theory.link_theory(a100, True, (12, 25.0))["basis"].endswith("一致）")
        fewer = theory.link_theory(a100, True, (11, 25.0))
        assert fewer["uni_gbs"] == 275.0 and "规格表折算值是 300" in fewer["basis"]

    def test_rated_and_running_memory_speed_are_shown(self):
        raw = {"memory_dimms": REAL_DIMMS, "lscpu": LSCPU, "memory": RAW["memory"]}
        hw = hardware.parse_hardware(raw)
        assert (hw["dimm_channels"], hw["mem_speed_mtps"], hw["mem_rated_mtps"]) == (16, 2933, 3200)
        table = dict(analyze.describe_hardware(hw, analyze.node_profile(raw, {})[2]))
        assert "32 条 DDR4" in table["内存"]
        # 32 根插在 16 个通道上：每通道 2 根，2933 MT/s 是 EPYC 7003 的平台规格，不是降频
        assert "运行频率 2933 MT/s（内存条标称 3200 MT/s；每条通道插 2 根时按平台规格运行在 2933 MT/s）" in table["内存"]

    def test_missing_commands_leave_fields_out(self):
        # 采集时命令不存在或没有权限：文件里只有一行报错，解析不能因此中断（2026-12-23）
        failed = "bash: nvidia-smi: command not found\n##### EXIT CODE: 127\n"
        for name in ("gpu_list", "gpu_query", "gpu_topo", "nvlink_status", "nvlink_caps", "rdma"):
            assert hardware.parse_hardware({name: failed}) == {}, name
        assert hardware.parse_hardware({}) == {}
        assert hardware.parse_hardware({"memory_dimms": "dmidecode: /dev/mem: Permission denied\n"}) == {}

    def test_manual_collection_script_collects_the_same_items(self):
        # 手工采集脚本（节点上运行）和步骤 47 读的项目必须一致，否则手工采集的信息报告读不到
        script = open(os.path.join(os.path.dirname(__file__), "..", "scripts", "collect_hardware_information.sh"),
                      encoding="utf-8").read()
        names = set(re.findall(r"(?m)^save\s+(\w+)\s", script))
        assert names == {name for name, _ in hardware.HARDWARE_COMMANDS}
        assert "set -u" in script          # 变量没赋值时立即退出，不往别处写文件


class TestAnalyze:
    def test_failed_probe_is_not_mistaken_for_absent_nvlink(self):
        # 2026-12-23：拓扑命令没装 / 没权限时，不能得出"这台 A100 没有 NVLink"的结论去套 PCIe 的理论值
        failed = "bash: nvidia-smi: command not found\n##### EXIT CODE: 127\n"
        gpu = {"gpu_list": "GPU 0: NVIDIA A100-SXM4-80GB (UUID: x)\n"}
        hw, profile, link = analyze.node_profile(dict(gpu, gpu_topo=failed, nvlink_status=failed), {})
        assert link["type"] == "NVLink" and link["uni_gbs"] == 300.0
        # 命令执行成功、拓扑里确实没有 NVLink：按实测处理
        probed = dict(gpu, gpu_topo="GPU0 X PXB\nGPU1 PXB X\n")
        assert analyze.node_profile(probed, {})[2]["type"] == "PCIe"

    def setup_method(self):
        self.node = analyze.analyze_node(RAW, logs(), hostname=HOSTNAME)

    def test_hardware_table(self):
        table = dict(self.node["hardware"])
        assert "128 物理核" in table["CPU"] and table["内存"].startswith("2048 GB")
        assert table["GPU"].startswith("8 × NVIDIA A100-SXM4-80GB")
        assert table["InfiniBand 网卡"] == "2 口 × 200 Gbps InfiniBand（MT4123），1 口未激活"

    def test_nccl_against_acceptance_line(self):
        result = self.node["tests"]["nccl"]
        bandwidth = row(result, "all_reduce 总线带宽")
        # 样本日志里的最大总线带宽是 475.44：高于验收线 230，也高于理论值 300（不截断）
        assert bandwidth["measured"] == 475.44 and bandwidth["verdict"] == "PASS"
        assert bandwidth["utilization"] == 158.5 and "高于验收线" in bandwidth["note"]
        assert row(result, "最小时延")["verdict"] == "UNKNOWN"
        assert len(result["sweeps"]["all_reduce_default"]) == 4

    def test_invalid_nccl_result_fails(self):
        failed = logs().copy()
        failed["all_reduce_perf_gpu02.log"] = "NCCL WARN NET/IB : No interface found\n"
        result = analyze.analyze_node(RAW, failed, hostname=HOSTNAME)["tests"]["nccl"]
        assert result["verdict"] == "FAIL" and "结果表不完整" in result["rows"][0]["note"]

    def test_gpuburn_pass_and_warning(self):
        result = self.node["tests"]["gpuburn"]
        assert result["verdict"] == "PASS"
        average = row(result, "平均算力")
        assert average["measured"] == pytest.approx(143.75) and average["theory"] == 156.0
        assert average["utilization"] == pytest.approx(92.1) and "高于验收线" in average["note"]
        assert row(result, "稳定性")["text"] == "8/8 张卡 OK" and row(result, "最高温度")["measured"] == 65
        assert row(result, "双精度档")["verdict"] == "MISSING"            # 只跑了 tc 档

        slow = analyze.analyze_node(RAW, logs(gpuburn=gpuburn_text([64000] * 7 + [30000])))["tests"]["gpuburn"]
        average = row(slow, "平均算力")
        assert average["verdict"] == "WARN" and "低于验收线" in average["note"] and "GPU 7" in average["note"]

    def test_stream_below_sixty_percent_fails(self):
        result = self.node["tests"]["stream"]
        triad = row(result, "STREAM Triad")
        assert triad["measured"] == 237.8 and triad["theory"] == 409.6 and triad["utilization"] == 58.1
        assert triad["verdict"] == "FAIL" and result["memory"]["estimated"] is True
        # Copy / Add 不判定，也不与理论带宽比（每个元素读写的字节数和 Triad 不同），改为和 Triad 比
        copy = row(result, "Copy")
        assert copy["verdict"] == "UNKNOWN" and copy["theory"] is None and copy["note"] == "相当于 Triad 的 79%"
        # 样本里 Scale（97.8）只有 Copy（188.7）的一半：两者读写的字节数相同，差这么多是异常，要提出来
        scale = row(result, "Scale")
        assert scale["verdict"] == "WARN" and "只有 Copy 的 52%" in scale["note"]

    def test_stream_unstable_run_is_pointed_out(self):
        unstable = logs()
        del unstable["stream_summary_gpu02.log"]
        unstable["stream_gpu02.log"] = STREAM_RAW
        triad = row(analyze.analyze_node(RAW, unstable, hostname=HOSTNAME)["tests"]["stream"], "STREAM Triad")
        assert triad["measured"] == pytest.approx(237.7892) and triad["verdict"] == "FAIL"
        assert "各次运行的耗时相差很大" in triad["note"] and "Copy 最快 8.5 ms、平均 39.7 ms" in triad["note"]

        # 各次耗时接近、Scale 与 Copy 接近的正常运行：不加这些说明
        stable = dict(unstable, **{"stream_gpu02.log": STREAM_RAW_STABLE})
        result = analyze.analyze_node(RAW, stable, hostname=HOSTNAME)["tests"]["stream"]
        assert "耗时" not in row(result, "STREAM Triad")["note"]          # 只剩按比例判定的说明
        assert row(result, "Scale")["verdict"] == "UNKNOWN"
        assert row(result, "Scale")["note"] == "相当于 Triad 的 92%"

    def test_result_files_of_other_hostnames_are_ignored(self):
        # 2026-12-23：结果目录里留着这台节点改主机名之前的旧文件，按文件名顺序遍历时排在后面的旧文件
        # 把本次的覆盖了，报告里出现 GPU Burn 7 张卡 0 GFLOPS、alltoall 不达标
        stale = {
            "all_reduce_perf_old-host.log": "NCCL WARN NET/IB : No interface found\n",      # 是一份失败的结果
            "alltoall_perf_ring_old-host.log": NCCL_ALL_REDUCE,
            "gpuburn_old-host.log": gpuburn_text([31049, 0, 0, 0, 29804, 28834, 0, 0]),
            "gpuburn_tc_old-host.log": gpuburn_text([144800, 28975] + [0] * 6),
            "sysbench_old-host.log": "线程数: 1 |     events per second:    1.00,\n",
        }
        node = analyze.analyze_node(RAW, dict(logs(), **stale), hostname=HOSTNAME)
        assert node["tests"]["gpuburn"]["verdict"] == "PASS"
        assert row(node["tests"]["gpuburn"], "平均算力")["measured"] == pytest.approx(143.75)
        assert node["tests"]["nccl"]["verdict"] == "PASS"
        assert not [item for item in node["tests"]["nccl"]["rows"] if "alltoall" in item["item"]]
        assert node["tests"]["sysbench"]["tiers"][0] == (1, 1000.1)
        assert node["other_host_files"] == sorted(stale)

        # 本节点这次没有某项结果时，是"未采集"，不会退回去用旧主机名的文件
        without = dict(logs(), **stale)
        del without["gpuburn_tc_gpu02.log"]
        node = analyze.analyze_node(RAW, without, hostname=HOSTNAME)
        assert node["tests"]["gpuburn"]["verdict"] == "MISSING"
        # 不知道主机名时无法区分，全部保留
        assert analyze.analyze_node(RAW, dict(logs(), **stale))["other_host_files"] == []

    def test_hostname_in_file_names(self):
        for name in ("gpuburn_tc_gpu02.log", "gpuburn_gpu02.log", "stream_gpu02.log", "stream_summary_gpu02.log",
                     "alltoall_perf_ring_gpu02.log", "sysbench_gpu02.log", "cublas_gpu02.log"):
            assert analyze.hostname_of(name) == "gpu02", name
        # 这些文件名里没有主机名：cuBLAS 的每卡原始文件、显卡配对测试、多机测试
        for name in ("cublas_ddd_gpu0.log", "cublas_ddd_gpu0_retry.log", "all_reduce_perf_pair_0_1_gpu02.log",
                     "all_reduce_perf_multinode_8gpu.log"):
            assert analyze.hostname_of(name) is None, name
        # 2026-12-24 起步骤 40 写的每卡原始文件带主机名（各节点并行测试，共用目录里的文件不能同名）
        for name in ("cublas_ddd_gpu0_gpu02.log", "cublas_ddd_gpu0_retry_gpu02.log", "cublas_sss_fast_tf32_gpu7_gpu02.log"):
            assert analyze.hostname_of(name) == "gpu02", name

    def test_nccl_files_must_end_with_the_node_hostname(self):
        assert analyze._nccl_log("alltoall_perf_gpu02.log", "gpu02") == ("alltoall", "default")
        assert analyze._nccl_log("all_reduce_perf_tree_gpu02.log", "gpu02") == ("all_reduce", "tree")
        assert analyze._nccl_log("alltoall_perf_old-host.log", "gpu02") is None
        assert analyze._nccl_log("all_reduce_perf_multinode_8gpu.log", "gpu02") is None
        # 不知道主机名时放宽
        assert analyze._nccl_log("alltoall_perf_old-host.log") == ("alltoall", "default")

    def test_cublas_reports_the_missing_library_once(self):
        result = self.node["tests"]["cublas"]
        assert result["verdict"] == "FAIL"
        fp64 = row(result, "ddd")
        assert fp64["verdict"] == "FAIL" and "libcublasLt.so.12" in fp64["note"]
        assert row(result, "qqssq")["verdict"] == "NA"                    # 这型 GPU 不支持 FP8
        assert row(result, "tst")["verdict"] == "MISSING"                 # 这次没有运行

    def test_cublas_measured_values(self):
        measured = logs()
        measured.pop("cublas_ddd_gpu0.log")
        for gpu in range(8):
            measured["cublas_tst_gpu%d.log" % gpu] = "^^^^ CUDA : elapsed = 2 sec, Gflops = 296000.0\n"
        result = analyze.analyze_node(RAW, measured, hostname=HOSTNAME)["tests"]["cublas"]
        bf16 = row(result, "tst")
        assert bf16["measured"] == 296.0 and bf16["utilization"] == pytest.approx(94.9)
        assert bf16["verdict"] == "PASS" and len(bf16["extra"]["per_gpu"]) == 8

    def test_cublas_values_come_from_the_nodes_own_summary(self):
        # 每卡的原始文件不带主机名：多台节点共用结果目录时，留下的是最后跑完的那台节点的数值；
        # 步骤 40 另存的汇总文件 cublas_<主机名>.log 才属于本节点
        shared = logs()
        shared.pop("cublas_ddd_gpu0.log")
        for gpu in range(8):
            for mode in ("ddd", "tst"):
                shared["cublas_%s_gpu%d.log" % (mode, gpu)] = "^^^^ CUDA : elapsed = 2 sec, Gflops = 99999.0\n"
        shared["cublas_gpu02.log"] = "GPU 0 | FP64: 19407.0 | TF32: N/A | BF16: N/A\nGPU 1 | FP64: 19393.0 | BF16: N/A | hsh: 284248.3\n"
        result = analyze.analyze_node(RAW, shared, hostname=HOSTNAME)["tests"]["cublas"]
        assert row(result, "ddd")["measured"] == pytest.approx(19.4)
        assert row(result, "sss")["verdict"] == "MISSING"
        # 汇总里没有数值的精度说明本节点这一次没有跑出结果，不拿原始文件里别的节点的数值充数
        bf16 = row(result, "tst")
        assert bf16["verdict"] == "FAIL" and bf16["measured"] is None and "没有读到算力结果" in bf16["note"]
        assert row(result, "hsh")["extra"]["per_gpu"] == {1: 284248.3}         # 汇总里只有 GPU 1 跑了这一项

    def test_per_card_logs_with_a_hostname_belong_to_that_node(self):
        """步骤 40 现在给每卡的原始文件带上主机名：本节点的照常使用，别的节点留在共用目录里的不再混进来"""
        own = {"cublas_tst_gpu%d_%s.log" % (gpu, HOSTNAME): "^^^^ CUDA : elapsed = 2 sec, Gflops = 296000.0\n"
               for gpu in range(8)}
        own["cublas_ddd_gpu0_retry_%s.log" % HOSTNAME] = logs()["cublas_ddd_gpu0.log"]
        foreign = {"cublas_tst_gpu0_gpu23.log": "^^^^ CUDA : elapsed = 2 sec, Gflops = 99999.0\n",
                   "cublas_ddd_gpu0_gpu23.log": "^^^^ CUDA : elapsed = 2 sec, Gflops = 99000.0\n"}
        node = analyze.analyze_node(RAW, dict(own, **foreign), hostname=HOSTNAME)
        result = node["tests"]["cublas"]
        assert node["other_host_files"] == sorted(foreign)
        assert row(result, "tst")["measured"] == pytest.approx(296.0)      # 不是别的节点的 99999
        assert row(result, "ddd")["verdict"] == "FAIL" and "libcublasLt.so.12" in row(result, "ddd")["note"]

    def test_sysbench_is_recorded_only(self):
        result = self.node["tests"]["sysbench"]
        assert result["verdict"] == "UNKNOWN" and result["tiers"] == [(1, 1000.1), (2, 1950.2), (4, 3800.0)]
        # 这份样本只有 4 个线程档位，相对 128 个物理核只有约 3%
        assert row(result, "多线程扩展效率")["measured"] == pytest.approx(3.0)

    def test_issues_list_only_real_problems(self):
        issues = self.node["issues"]
        assert any("STREAM" in issue and "58%" in issue for issue in issues)
        assert any("libcublasLt.so.12" for issue in issues)
        assert not any("双精度档" in issue for issue in issues)            # 没运行的档位不算问题

    def test_no_data_at_all(self):
        node = analyze.analyze_node({}, {}, hostname="x")
        assert [node["tests"][key]["verdict"] for key in analyze.TEST_TITLES] == ["MISSING"] * 5


class TestRender:
    def test_markdown_and_html(self):
        node = analyze.analyze_node(RAW, logs(), hostname=HOSTNAME)
        markdown, html = render.render([(HOSTNAME, node)], {"cluster": "c1", "collected_at": "t"})
        for header in ("结论总表", "关键指标", "机器配置", "问题与建议"):
            assert "## " in markdown and header in markdown
        assert "| all_reduce 总线带宽 | 475.44 GB/s | 300.0 GB/s | 158.5% |" in markdown
        assert "| STREAM Triad | 237.80 GB/s | 409.6 GB/s | 58.1% |" in markdown and "**不达标**" in markdown
        assert "<table>" in html and 'class="badge fail">不达标</span>' in html and "158.5%" in html
        assert "http://" not in html and "https://" not in html
        assert "仅记录" in markdown and "未采集" in markdown

    def test_report_says_which_result_files_were_not_used(self):
        mixed = logs()
        mixed["gpuburn_tc_old-host.log"] = "left over\n"
        mixed["sysbench_old-host.log"] = "left over\n"
        node = analyze.analyze_node(RAW, mixed, hostname=HOSTNAME)
        markdown, html = render.render([(HOSTNAME, node)], {})
        assert "另有 2 个文件名带其它主机名（old-host）的结果文件" in markdown
        assert "另有 2 个文件名带其它主机名（old-host）的结果文件" in html
        # Scale 异常虽然出在"只记录"的行上，也要列进问题与建议
        assert any("STREAM Scale（只记录）：相当于 Triad 的 41%；Scale 与 Copy 读写的字节数相同" in issue
                   for issue in node["issues"])
        assert "STREAM Scale（只记录）" in markdown.split("问题与建议")[1]

    def test_effects_are_escaped(self):
        doc = render.Document("t")
        doc.table(["a", "b"], [["<script>alert(1)</script>", ("badge", "达标")]], verdict_col=1)
        assert "&lt;script&gt;" in doc.html() and 'badge pass">达标</span>' in doc.html()
        assert "<script>" not in doc.html()


# ---------------------------------------------------------------------------
# 客户口径
# ---------------------------------------------------------------------------
# 各项都正常的一次测试：STREAM 各内核的比例正常、sysbench 跑满了线程
STREAM_SUMMARY_OK = "STREAM Rates GB/s: Copy=228.0 Scale=227.0 Add=250.0 Triad=248.0\nSTREAM Threads: 128\n"
SYSBENCH_OK = ("线程数: 1 |     events per second:   1000.10,\n"
               "线程数: 128 |     events per second:   118000.00,\n")
# 只出现在内部口径的报告里的字样：理论值、验收线、"仅记录"；客户报告也不写只用于判定的参照值
INTERNAL_TERMS = ("理论", "验收", "仅记录", "只记录", "规格表", "基准")


def customer_source(hostname, slow_card=None, card_value=250000.0, replace=None):
    """一台各项正常的 A100 节点的结果文件。slow_card 指定的那张卡 BF16 算力等于 card_value；
    replace 是 {文件名: 内容}，文件名里的 gpu02 会换成这台节点的主机名，内容为 None 表示没有这个文件"""
    data = {name.replace(HOSTNAME, hostname): text for name, text in logs().items()}
    data.pop("cublas_ddd_gpu0.log")
    data.update({"stream_summary_%s.log" % hostname: STREAM_SUMMARY_OK, "sysbench_%s.log" % hostname: SYSBENCH_OK})
    for gpu in range(8):
        value = card_value if gpu == slow_card else 296000.0
        data["cublas_tst_gpu%d.log" % gpu] = "^^^^ CUDA : elapsed = 2 sec, Gflops = %s\n" % value
    for name, text in (replace or {}).items():
        if text is None:
            data.pop(name.replace(HOSTNAME, hostname), None)
        else:
            data[name.replace(HOSTNAME, hostname)] = text
    return data


def write_nodes_bundle(path, nodes):
    """按采集目录的结构写一份测试数据：nodes 是 {主机名: 结果文件}，每台节点带上完整的硬件信息"""
    for hostname, files in nodes.items():
        for folder, sources in (("hardware", RAW), ("result", files)):
            os.makedirs(os.path.join(path, hostname, folder))
            for name, text in sources.items():
                name = name + (".txt" if folder == "hardware" else "")
                with open(os.path.join(path, hostname, folder, name), "w", encoding="utf-8") as handle:
                    handle.write(text)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "meta.json"), "w", encoding="utf-8") as handle:
        handle.write(json.dumps({"cluster": "c1", "nodes": [{"hostname": host} for host in nodes]}))


def customer_node(hostname, **kwargs):
    return analyze.analyze_node(RAW, customer_source(hostname, **kwargs), hostname=hostname)


def scaled(node, key, fragment, factor):
    """把一项实测值乘以一个比例（模拟一台偏慢的节点），返回这一行"""
    target = row(node["tests"][key], fragment)
    target["measured"] = round(target["measured"] * factor, 4)
    return target


def rebased(nodes, baseline=None):
    """按客户口径重新判定 [(主机名, 分析结果)]，baseline 是以前的测试数据的同一结构；返回 {主机名: 分析结果}"""
    return dict(customer.apply(nodes, baseline))


@pytest.fixture
def without_recorded_reference(monkeypatch):
    """工具里没有记录这种显卡的参照数据：客户口径退回到以本次被测的节点互为参照"""
    monkeypatch.setattr(customer, "RECORDED_BASELINES", {})


class TestCustomerAudience:
    """客户口径：每项只列实测值和结论，结论由实测值与参照数据的差距得出"""

    write_bundle = staticmethod(write_nodes_bundle)

    @staticmethod
    def verdicts(node):
        return {target["verdict"] for test in node["tests"].values() for target in test["rows"]}

    def test_report_lists_only_measured_values_and_conclusions(self, tmp_path, without_recorded_reference):
        self.write_bundle(str(tmp_path / "bundle"), {HOSTNAME: customer_source(HOSTNAME), "gpu23": customer_source("gpu23")})
        report = render.build(str(tmp_path / "bundle"), str(tmp_path / "work"), audience="customer")
        markdown = report["markdown"]

        for text in (markdown, report["html"]):
            assert not [term for term in INTERNAL_TERMS if term in text]
        assert "| 测试项 | 实测值 | 结论 |" in markdown and "| 说明 |" not in markdown
        assert "| all_reduce 总线带宽 | 475.44 GB/s | 达标 |" in markdown
        assert "| gpu23 | NCCL 单机多卡通信 | 475.44 GB/s | 达标 |" in markdown     # 关键指标
        assert "cuBLAS 各精度：与参照数据的差距不超过 5%" in markdown                    # 口径说明里写明容差
        # 版式与客户报告的模板一致：没有运行、不适用的项不列，NCCL 只列总线带宽
        for absent in ("最小时延", "算法带宽", "这一次没有运行", "不支持这种精度", "双精度档", "FP8", "内存理论带宽"):
            assert absent not in markdown, absent
        # STREAM 的四个内核都列出来，并说明它们之间的带宽为什么会有差别
        for kernel in ("Copy", "Scale", "Add", "Triad"):
            assert "| STREAM %s |" % kernel in markdown, kernel
        assert ("Copy、Scale 每个元素读 1 个、写 1 个，Add、Triad 读 2 个、写 1 个。"
                "多数机器上 Copy、Scale 的带宽比 Triad 低 10%~20%，属于正常现象") in markdown
        # 每一项都有结论，不再有"仅记录"；两台节点各项一致，五项测试都达标
        for _, node in report["nodes"]:
            assert self.verdicts(node) == {"PASS"}
            assert {node["tests"][key]["verdict"] for key in analyze.TEST_TITLES} == {"PASS"}

    @pytest.mark.parametrize("factor, verdict", [(0.96, "PASS"), (0.88, "WARN"), (0.70, "FAIL")])
    def test_slower_node_is_judged_by_its_gap_to_the_best_node(self, factor, verdict, without_recorded_reference):
        first, second = customer_node(HOSTNAME), customer_node("gpu23")
        original = scaled(second, "nccl", "all_reduce 总线带宽", factor)
        nodes = rebased([(HOSTNAME, first), ("gpu23", second)])

        target = row(nodes["gpu23"]["tests"]["nccl"], "all_reduce 总线带宽")
        assert target["baseline"] == 475.44 and target["gap"] == round((1 - factor) * 100, 1)
        assert (target["verdict"], target["note"]) == (verdict, "")        # 差距只用于判定，不写进报告
        assert nodes["gpu23"]["tests"]["nccl"]["verdict"] == verdict
        # 传入的分析结果不被改动：内部口径下这一行仍按验收线判定（高于 230 GB/s）
        assert original["verdict"] == "PASS" and "baseline" not in original

    @pytest.mark.parametrize("key, fragment, factors, expected", [
        # 第二台节点的实测值乘以 factors 里的比例时，结论依次是 expected；容差见 customer.TOLERANCES
        ("cublas", "BF16", (0.97, 0.93, 0.80), ("PASS", "WARN", "FAIL")),            # 算力：容差 5%，告警上限 15%
        ("gpuburn", "平均算力", (0.95, 0.85, 0.70), ("PASS", "WARN", "FAIL")),       # 带宽类：10% / 20%
        ("stream", "STREAM Triad", (0.92, 0.85, 0.70), ("PASS", "WARN", "FAIL")),
        ("sysbench", "峰值", (0.95, 0.85, 0.70), ("PASS", "WARN", "FAIL")),
    ])
    def test_tolerance_depends_on_how_stable_the_value_is(self, key, fragment, factors, expected, without_recorded_reference):
        for factor, verdict in zip(factors, expected):
            first, second = customer_node(HOSTNAME), customer_node("gpu23")
            scaled(second, key, fragment, factor)
            result = rebased([(HOSTNAME, first), ("gpu23", second)])["gpu23"]["tests"][key]
            assert (row(result, fragment)["verdict"], result["verdict"]) == (verdict, verdict), (key, factor)

    def test_a_slow_card_is_reported_with_its_node(self, without_recorded_reference):
        first = customer_node(HOSTNAME)
        second = customer_node("gpu23", slow_card=3)                    # GPU 3 的 BF16 比别的卡低 15.5%
        target = row(rebased([(HOSTNAME, first), ("gpu23", second)])["gpu23"]["tests"]["cublas"], "BF16")
        assert target["verdict"] == "FAIL" and "偏慢的显卡: gpu23 GPU 3（低 15.5%）" in target["note"]
        others = row(rebased([(HOSTNAME, first), ("gpu23", second)])[HOSTNAME]["tests"]["cublas"], "BF16")
        # 只慢 2% 的卡在容差之内，不提
        slight = customer_node("gpu23", slow_card=5, card_value=290000.0)
        target = row(rebased([(HOSTNAME, first), ("gpu23", slight)])["gpu23"]["tests"]["cublas"], "BF16")
        assert target["verdict"] == "PASS" and "偏慢" not in target["note"]

    @pytest.mark.parametrize("replace, key, fragment, note", [
        ({"gpuburn_tc_": gpuburn_text([142000] * 8, temp=95)}, "gpuburn", "最高温度", "95"),                        # 温度达到上限
        ({"stream_summary_": None, "stream_": STREAM_RAW}, "stream", "STREAM Triad", "各次运行的耗时相差较大"),    # 测试过程不稳定
        ({"stream_summary_": STREAM_SUMMARY}, "stream", "STREAM Scale", "Scale 明显偏低"),                         # Scale 只有 Copy 的一半
        ({"sysbench_": SYSBENCH}, "sysbench", "多线程扩展效率", "线性增长"),                                       # 扩展效率只有 3%
    ])
    def test_checks_that_do_not_need_a_reference_are_kept(self, replace, key, fragment, note):
        """与参照数据无关的检查照常保留：各次运行是否稳定写在 Triad 这一行，Scale 与 Copy 是否接近写在 Scale 这一行"""
        second = customer_node("gpu23", replace={name + HOSTNAME + ".log": text for name, text in replace.items()})
        target = row(rebased([(HOSTNAME, customer_node(HOSTNAME)), ("gpu23", second)])["gpu23"]["tests"][key], fragment)
        assert target["verdict"] in ("WARN", "FAIL") and note in target["note"]

    @pytest.mark.parametrize("value, verdict", [(92.2, "PASS"), (84.9, "WARN"), (3.0, "WARN")])
    def test_sysbench_scaling_is_judged_on_its_own(self, value, verdict):
        """多线程扩展效率是 CPU 自身的性质，不与任何数据比较，低于 85% 提示"""
        text = ("线程数: 1 |     events per second:   1000.00,\n"
                "线程数: 128 |     events per second:   %.2f,\n" % (1280.0 * value))
        second = customer_node("gpu23", replace={"sysbench_%s.log" % HOSTNAME: text})
        target = row(rebased([(HOSTNAME, customer_node(HOSTNAME)), ("gpu23", second)])["gpu23"]["tests"]["sysbench"],
                     "多线程扩展效率")
        assert (target["verdict"], target["baseline"]) == (verdict, None)

    def test_a_single_node_needs_previous_test_data(self, without_recorded_reference):
        """既没有指定以前的测试数据、工具里也没有记录参照数据时，只有一台节点判不了，要说明原因"""
        with pytest.raises(ValueError, match="至少需要两台.*--report-baseline"):
            customer.apply([(HOSTNAME, customer_node(HOSTNAME))])

    def test_item_measured_on_one_node_only_is_not_compared(self, without_recorded_reference):
        second = customer_node("gpu23", replace={"all_reduce_perf_%s.log" % HOSTNAME: None})
        target = row(rebased([(HOSTNAME, customer_node(HOSTNAME)), ("gpu23", second)])[HOSTNAME]["tests"]["nccl"], "总线带宽")
        assert (target["verdict"], target["baseline"], target["gap"]) == ("PASS", None, None)

    # ---- 以以前的测试数据为参照 ----
    @staticmethod
    def reference():
        """以前一次测试留下的两台节点（gpu02、gpu23）的分析结果"""
        return [(HOSTNAME, customer_node(HOSTNAME)), ("gpu23", customer_node("gpu23"))]

    def test_previous_test_data_replaces_the_recorded_reference(self):
        """指定了以前的测试数据时用它作参照，代替工具里记录的那一份"""
        single = [("gpu24", customer_node("gpu24"))]
        target = row(rebased(single, self.reference())["gpu24"]["tests"]["nccl"], "all_reduce 总线带宽")
        assert (target["verdict"], target["baseline"], target["gap"]) == ("PASS", 475.44, 0.0)

        # 与参照数据里的最佳值比较：参照值是 534.0，这一台节点低 11%，是告警
        faster = customer_node(HOSTNAME)
        row(faster["tests"]["nccl"], "all_reduce 总线带宽")["measured"] = 534.0
        nodes = rebased(single, [(HOSTNAME, faster)] + self.reference()[1:])
        target = row(nodes["gpu24"]["tests"]["nccl"], "all_reduce 总线带宽")
        assert (target["verdict"], target["baseline"], target["gap"]) == ("WARN", 534.0, 11.0)

    def test_with_a_reference_the_nodes_under_test_are_not_compared_with_each_other(self, without_recorded_reference):
        first, second = customer_node("gpu21"), customer_node("gpu22")
        scaled(first, "nccl", "all_reduce 总线带宽", 0.80)
        scaled(second, "nccl", "all_reduce 总线带宽", 0.70)
        current = [("gpu21", first), ("gpu22", second)]
        nodes = rebased(current, self.reference())
        verdicts = [row(nodes[host]["tests"]["nccl"], "总线带宽")["verdict"] for host in ("gpu21", "gpu22")]
        assert verdicts == ["WARN", "FAIL"]
        # 工具里没有记录参照数据、也没有指定时，两台节点互为参照：较好的那台就是参照值，判为达标
        assert row(rebased(current)["gpu21"]["tests"]["nccl"], "总线带宽")["verdict"] == "PASS"

    def test_a_slow_card_is_found_on_a_single_node(self):
        reference = [(HOSTNAME, customer_node(HOSTNAME))]
        single = [("gpu24", customer_node("gpu24", slow_card=3))]
        target = row(rebased(single, reference)["gpu24"]["tests"]["cublas"], "BF16")
        assert target["verdict"] == "FAIL" and "偏慢的显卡: gpu24 GPU 3（低 15.5%）" in target["note"]

    def test_items_missing_from_the_reference_fall_back_to_the_other_nodes(self):
        reference = [("gpu99", customer_node("gpu99", replace={"all_reduce_perf_%s.log" % HOSTNAME: None}))]
        first, second = customer_node(HOSTNAME), customer_node("gpu23")
        scaled(second, "nccl", "all_reduce 总线带宽", 0.70)
        # 参照数据里没有这一项：退回到本次报告里的其它节点
        nodes = rebased([(HOSTNAME, first), ("gpu23", second)], reference)
        target = row(nodes["gpu23"]["tests"]["nccl"], "总线带宽")
        assert (target["verdict"], target["baseline"], target["gap"]) == ("FAIL", 475.44, 30.0)
        # 只有一台节点、参照数据里又没有这一项：没有可比较的数据
        target = row(rebased([("gpu23", second)], reference)["gpu23"]["tests"]["nccl"], "总线带宽")
        assert (target["verdict"], target["baseline"], target["gap"]) == ("PASS", None, None)

    # ---- 工具里记录的参照数据 ----
    def test_the_recorded_reference_is_used_by_default(self):
        """不指定以前的测试数据时与工具里记录的参照数据比较，所以只测一台节点也能出报告"""
        record = customer.RECORDED_BASELINES["a100"]["nccl"]["all_reduce 总线带宽"]["value"]
        for factor, verdict in ((1.0, "PASS"), (0.95, "PASS"), (0.85, "WARN"), (0.70, "FAIL")):
            single = customer_node("gpu24")
            row(single["tests"]["nccl"], "all_reduce 总线带宽")["measured"] = record * factor
            target = row(rebased([("gpu24", single)])["gpu24"]["tests"]["nccl"], "all_reduce 总线带宽")
            assert (target["verdict"], target["baseline"], target["gap"]) == (
                verdict, record, round((1 - factor) * 100, 1)), factor

    def test_every_node_is_judged_against_the_recorded_reference(self):
        """一次测多台时同样与记录的参照数据比较，节点之间不再互相比较：两台都低于记录值的 10% 时都是告警"""
        record = customer.RECORDED_BASELINES["a100"]["nccl"]["all_reduce 总线带宽"]["value"]
        nodes = []
        for hostname in ("gpu21", "gpu22"):
            node = customer_node(hostname)
            row(node["tests"]["nccl"], "all_reduce 总线带宽")["measured"] = record * 0.85
            nodes.append((hostname, node))
        targets = [row(node["tests"]["nccl"], "all_reduce 总线带宽") for _, node in rebased(nodes).items()]
        assert [(target["verdict"], target["baseline"]) for target in targets] == [("WARN", record), ("WARN", record)]

    def test_recorded_reference_matches_the_item_names_of_the_analysis(self):
        """记录按 analyze 给出的项目名匹配：analyze 改了项目名时这里会失败，要同步更新记录"""
        recorded = customer.RECORDED_BASELINES["a100"]
        for key, items in customer.baseline_of(self.reference()).items():
            assert items, key
            for item in items:
                assert recorded[key][item]["value"] > 0, (key, item)

    def test_needs_a100_for_both_the_nodes_and_the_reference(self):
        one = (HOSTNAME, customer_node(HOSTNAME))
        h800 = dict(RAW, gpu_list=RAW["gpu_list"].replace("A100-SXM4-80GB", "H800"))
        other = ("gpu23", analyze.analyze_node(h800, customer_source("gpu23"), hostname="gpu23"))
        with pytest.raises(ValueError, match="本次被测的显卡是"):
            rebased([one, other], self.reference())
        with pytest.raises(ValueError, match="参照数据里的显卡是"):
            rebased([one], [other])

    def test_switch_on_the_command_line_and_in_the_config(self, tmp_path, capsys, monkeypatch):
        nodes = {HOSTNAME: customer_source(HOSTNAME), "gpu23": customer_source("gpu23")}
        self.write_bundle(str(tmp_path / "two"), nodes)
        self.write_bundle(str(tmp_path / "one"), {"gpu24": customer_source("gpu24")})
        for hostname, files in nodes.items():
            self.write_bundle(str(tmp_path / ("ref-" + hostname)), {hostname: files})

        def written(folder):
            name = next(name for name in os.listdir(str(tmp_path / folder)) if name.endswith(".md"))
            return open(os.path.join(str(tmp_path / folder), name), encoding="utf-8").read()

        assert render.main([str(tmp_path / "two"), "-o", str(tmp_path / "internal")]) == 0
        assert render.main([str(tmp_path / "two"), "-o", str(tmp_path / "customer"), "--audience", "customer"]) == 0
        assert "理论值" in written("internal") and "仅记录" in written("internal")      # 不指定时仍是内部口径
        assert not [term for term in INTERNAL_TERMS if term in written("customer")]

        # 只有一台节点：默认与工具里记录的参照数据比较，不带别的参数就能出报告
        one, single = str(tmp_path / "one"), str(tmp_path / "single")
        assert render.main([one, "-o", single, "--audience", "customer"]) == 0
        assert "| gpu24 | NCCL 单机多卡通信 | 475.44 GB/s | 达标 |" in written("single")

        # 工具里没有记录参照数据时不出报告并说明原因；指定以前的两份数据后就能出
        monkeypatch.setattr(customer, "RECORDED_BASELINES", {})
        none = str(tmp_path / "no-record")
        assert render.main([one, "-o", none, "--audience", "customer"]) == 1
        assert "至少需要两台" in capsys.readouterr().out and not os.path.exists(none)
        references = [str(tmp_path / ("ref-" + host)) for host in nodes]
        explicit = str(tmp_path / "explicit")
        assert render.main([one, "-o", explicit, "--audience", "customer",
                            "--baseline", references[0], "--baseline", references[1]]) == 0
        assert "| gpu24 | NCCL 单机多卡通信 | 475.44 GB/s | 达标 |" in written("explicit")

        def loaded(yaml_text):
            path = tmp_path / "versions.yaml"
            path.write_text(yaml_text, encoding="utf-8")
            return ConfigLoader(str(tmp_path)).load_versions_config(path.name).test_packages

        package = loaded("cuda: {}\n")
        assert (package.report_audience, package.report_baseline) == ("internal", None)
        assert loaded("test_packages:\n  report_audience: customer\n").report_audience == "customer"
        with pytest.raises(ValueError, match="report_audience"):                   # 写错的口径名不能被当成默认值
            loaded("test_packages:\n  report_audience: customers\n")
        # 参照数据：相对路径基于项目根目录（这里是 config 目录的上一级），可以写一份或多份
        root = tmp_path.parent.resolve()
        single_path = loaded("test_packages:\n  report_baseline: report/bundle_1.tar.gz\n").report_baseline
        assert single_path == [str(root / "report" / "bundle_1.tar.gz")]
        two_paths = loaded("test_packages:\n  report_baseline: [report/a.tar.gz, report/b.tar.gz]\n").report_baseline
        assert two_paths == [str(root / "report" / "a.tar.gz"), str(root / "report" / "b.tar.gz")]
        with pytest.raises(ValueError, match="report_baseline"):
            loaded("test_packages:\n  report_baseline: 3\n")

        from unittest.mock import patch
        from src.main import parse_args

        def parsed(*argv):                             # parse_args 读的是 sys.argv
            with patch("sys.argv", ["main.py"] + list(argv)):
                return parse_args()

        package = parsed()
        assert package.report_audience is None and package.report_baseline is None     # 不指定时用配置里的值
        assert parsed("--step", "47", "--report-audience", "customer").report_audience == "customer"
        assert parsed("--report-baseline", "a.tar.gz", "--report-baseline", "b.tar.gz").report_baseline == [
            "a.tar.gz", "b.tar.gz"]
        with pytest.raises(SystemExit):
            parsed("--report-audience", "customers")


class TestInputs:
    def write_bundle(self, path):
        node = os.path.join(path, "bundle", HOSTNAME)
        os.makedirs(os.path.join(node, "hardware"))
        os.makedirs(os.path.join(node, "result"))
        for name, text in logs().items():
            with open(os.path.join(node, "result", name), "w", encoding="utf-8") as handle:
                handle.write(text)
        with open(os.path.join(node, "hardware", "lscpu.txt"), "w", encoding="utf-8") as handle:
            handle.write(LSCPU)
        with open(os.path.join(path, "bundle", "meta.json"), "w", encoding="utf-8") as handle:
            handle.write('{"cluster": "c1", "nodes": [{"hostname": "%s"}]}' % HOSTNAME)

    def test_loose_directory_of_copied_logs(self, tmp_path):
        loose = tmp_path / "runlogcollect"
        loose.mkdir()
        for name, text in logs().items():
            (loose / name).write_text(text, encoding="utf-8")
        nodes, meta = render.load_nodes(str(loose))
        assert [entry[0] for entry in nodes] == [HOSTNAME] and nodes[0][2]["sysbench_gpu02.log"] == SYSBENCH

        # 压缩包里只有一个目录时，也按手工拷贝的结果处理
        archive = str(tmp_path / "copy.tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(str(loose), arcname="runlogcollect")
        nodes, _ = render.load_nodes(archive, str(tmp_path / "work"))
        assert len(nodes) == 1

    def test_archives_unpacked_into_the_same_work_directory_do_not_mix(self, tmp_path):
        """先出 02 的报告、再出 23 的：工作目录里留着上一次解开的 02，第二份读到的必须还是 23 的数据"""
        for hostname in (HOSTNAME, "gpu23"):
            source = str(tmp_path / ("data-" + hostname))
            write_nodes_bundle(source, {hostname: customer_source(hostname)})
            with tarfile.open(str(tmp_path / ("bundle_" + hostname + ".tar.gz")), "w:gz") as tar:
                tar.add(source, arcname="bundle_" + hostname)
        work = str(tmp_path / "work")
        first, _ = render.load_nodes(str(tmp_path / ("bundle_" + HOSTNAME + ".tar.gz")), work)
        second, _ = render.load_nodes(str(tmp_path / "bundle_gpu23.tar.gz"), work)
        assert [node[0] for node in first] == [HOSTNAME]
        assert [node[0] for node in second] == ["gpu23"], "第二份报告读到了上一次解开的数据"

    def test_loose_directory_hostname_ignores_cublas_raw_logs(self, tmp_path):
        # cuBLAS 的每卡原始文件比别的结果文件多得多，文件名结尾（gpu0 / retry）不是主机名，
        # 主机名只能从带主机名的文件里取
        loose = tmp_path / "copied"
        loose.mkdir()
        for mode in ("ddd", "sss", "tst"):
            for gpu in range(8):
                (loose / ("cublas_%s_gpu%d_retry.log" % (mode, gpu))).write_text("error\n", encoding="utf-8")
        (loose / "cublas_gpu02.log").write_text("GPU 0 | FP64: 19407.0\nGPU 1 | FP64: 19393.0\n", encoding="utf-8")
        (loose / "sysbench_gpu02.log").write_text(SYSBENCH, encoding="utf-8")
        nodes, _ = render.load_nodes(str(loose))
        assert nodes[0][0] == "gpu02"
        report = render.build(str(loose), str(tmp_path / "work"))
        assert row(report["nodes"][0][1]["tests"]["cublas"], "ddd")["measured"] == pytest.approx(19.4)

    def test_bundle_directory_and_archive(self, tmp_path):
        self.write_bundle(str(tmp_path))
        nodes, meta = render.load_nodes(str(tmp_path / "bundle"))
        assert meta["cluster"] == "c1" and nodes[0][0] == HOSTNAME and nodes[0][1]["lscpu"] == LSCPU

        archive = collect.write_bundle(str(tmp_path / "bundle"), str(tmp_path / "b.tar.gz"))
        assert os.path.exists(archive + ".md5")
        loaded, meta = render.load_nodes(archive, str(tmp_path / "work"))
        assert len(loaded) == 1 and loaded[0][1]["lscpu"] == LSCPU

    def test_end_to_end_report_files(self, tmp_path):
        self.write_bundle(str(tmp_path))
        paths = render.write_report(str(tmp_path / "bundle"), str(tmp_path / "out"))
        markdown = open(paths["markdown"], encoding="utf-8").read()
        assert "c1" in markdown and "GPU Burn Tensor Core档（参数 -tc） 平均算力" in markdown
        assert os.path.getsize(paths["html"]) > 1000

    def test_archive_with_escaping_path_is_rejected(self, tmp_path):
        evil = str(tmp_path / "evil.tar.gz")
        with tarfile.open(evil, "w:gz") as tar:
            info = tarfile.TarInfo("../evil.txt")
            info.size = 1
            import io
            tar.addfile(info, io.BytesIO(b"x"))
        with pytest.raises(ValueError):
            collect.open_bundle(evil, str(tmp_path / "work"))

    def test_not_a_bundle(self, tmp_path):
        assert collect.open_bundle(str(tmp_path), str(tmp_path))[1] == {}     # 目录里什么都没有
        assert render.main([str(tmp_path)]) == 1        # 目录里连结果文件都没有：报错，不生成任何文件
        assert not os.path.exists(os.path.join(os.getcwd(), "report"))
