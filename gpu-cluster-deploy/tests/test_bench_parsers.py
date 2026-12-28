"""
性能测试输出解析的单元测试（离线）

样本尽量用真实输出：NCCL 两段取自 H200 节点上 nccl-tests 2.18.3 的实际日志，
dmidecode 块取自同一台机器，GPU-Burn 的行格式对照 gpu_burn-drv.cpp 的打印语句，
STREAM 的行格式对照 stream.c 的打印语句。
"""

import pytest

from src.utils import bench_parsers as bp

# ---------------------------------------------------------------------------
# 样本
# ---------------------------------------------------------------------------
STREAM_OUTPUT = """\
-------------------------------------------------------------
STREAM version $Revision: 5.10 $
-------------------------------------------------------------
This system uses 8 bytes per array element.
-------------------------------------------------------------
Array size = 100000000 (elements), Offset = 0 (elements)
Memory per array = 762.9 MiB (= 0.7 GiB).
Each kernel will be executed 10 times.
 The *best* time for each kernel (excluding the first iteration)
 will be used to compute the reported bandwidth.
-------------------------------------------------------------
Number of Threads requested = 96
Number of Threads counted = 96
-------------------------------------------------------------
Your clock granularity/precision appears to be 1 microseconds.
Each test below will take on the order of 22000 microseconds.
   (= 22000 clock ticks)
-------------------------------------------------------------
Function    Best Rate MB/s  Avg time     Min time     Max time
Copy:            230931.8     0.006987     0.006932     0.007097
Scale:          229217.6     0.007003     0.006964     0.007074
Add:            245728.3     0.009816     0.009772     0.009979
Triad:          244262.0     0.009850     0.009826     0.009989
-------------------------------------------------------------
Solution Validates: avg error less than 1.000000e-013 on all three arrays
-------------------------------------------------------------
"""

NCCL_HEADER = """\
# nccl-tests version 2.18.3 nccl-headers=23004 nccl-library=23004
#
#                                                              out-of-place                       in-place
#       size         count      type   redop    root     time   algbw   busbw  #wrong     time   algbw   busbw  #wrong
#        (B)    (elements)                               (us)  (GB/s)  (GB/s)             (us)  (GB/s)  (GB/s)
"""

# 取自 H200 节点 all_reduce_perf 的实际日志（节选首尾几行）
NCCL_ALL_REDUCE = NCCL_HEADER + """\
           8             2     float     sum      -1    39.99    0.00    0.00       0    39.33    0.00    0.00       0
         512           128     float     sum      -1    40.53    0.01    0.02       0    40.46    0.01    0.02       0
  1073741824    268435456     float     sum      -1   4006.29   268.01   469.02       0   4006.23   268.02   469.03       0
  2147483648    536870912     float     sum      -1   7904.48   271.68   475.44       0   7909.50   271.51   475.14       0
# Out of bounds values : 0 OK
# Avg bus bandwidth    : 125.011
"""

# alltoall 的 in-place 段不校验，#wrong 列是 N/A 而不是数字
NCCL_ALLTOALL = NCCL_HEADER.replace("redop    root", "redop    root").replace("sum", "none") + """\
         512            64     float    none      -1    40.53    0.01    0.01       0    40.46    0.01    0.01     N/A
  2147483648    67108864     float    none      -1   5538.11   387.76   339.29       0   5536.50   387.88   339.39     N/A
"""

# 旧版本 nccl-tests：只有一段，没有 in-place
NCCL_OLD_FORMAT = """\
#       size         count      type   redop     time   algbw   busbw  #wrong
#        (B)    (elements)                     (us)  (GB/s)    (GB/s)
           8             2     float     sum    29.18    0.00     0.00       0
  2147483648    536870912     float     sum  9001.00   238.6    477.2       0
# Out of bounds values : 0 OK
"""

NCCL_FAILED = """\
# nccl-tests version 2.18.3
# Collective test starting: all_reduce_perf
NCCL WARN NET/IB : No interface found
all_reduce_perf: misc/alloc.cuh:24 NCCL failure 2 'unhandled system error'
"""

DMIDECODE = """\
Handle 0x1000, DMI type 16, 23 bytes
Physical Memory Array
	Number Of Devices: 4

Handle 0x1100, DMI type 17, 92 bytes
Memory Device
	Size: 64 GB
	Locator: ChannelA-DIMM0
	Bank Locator: P0 CHANNEL A
	Type: DDR5
	Speed: 5600 MT/s
	Configured Memory Speed: 4400 MT/s
	Non-Volatile Size: None
	Volatile Size: 64 GB

Handle 0x1101, DMI type 17, 92 bytes
Memory Device
	Size: 64 GB
	Locator: ChannelB-DIMM0
	Bank Locator: P0 CHANNEL B
	Type: DDR5
	Speed: 5600 MT/s
	Configured Memory Speed: 4400 MT/s
	Volatile Size: 64 GB

Handle 0x1102, DMI type 17, 92 bytes
Memory Device
	Size: No Module Installed
	Locator: ChannelD-DIMM0
	Bank Locator: P0 CHANNEL D
	Type: DDR5
	Volatile Size: None

Handle 0x1103, DMI type 17, 92 bytes
Memory Device
	Size: 64 GB
	Locator: P1 CHANNEL A DIMM 0
	Type: DDR5
	Speed: 5600 MT/s
	Configured Memory Speed: 4400 MT/s
"""

# H200 节点的实际形态：Locator 是 A1..A16 / B1..B16，不含通道名
# A / B 是两路 CPU，数字是这一路里的内存条序号：全机共 32 条（样本按实际形态完整列出）
DMIDECODE_NO_CHANNEL_NAME = "".join(
    "Handle 0x%04x, DMI type 17, 92 bytes\nMemory Device\n\tSize: 64 GB\n\tLocator: %s%d\n"
    "\tBank Locator: Not Specified\n\tType: DDR5\n\tSpeed: 5600 MT/s\n\tConfigured Memory Speed: 4400 MT/s\n\n"
    % (0x1100 + bank * 16 + index, "AB"[bank], index + 1) for bank in (0, 1) for index in range(16))

GPUBURN_OK = (
    "Burning for 900 seconds.\n"
    "10.1%  proc'd: 90 (33000 Gflop/s) - 90 (32900 Gflop/s) - 90 (33050 Gflop/s) - 90 (4200 Gflop/s)"
    "   errors: 0 - 0 - 0 - 0   temps: 74 C - 75 C - 74 C - 80 C\n"
    "\tSummary at:   Tue Dec 22 22:00:00 CST 2026\n\n"
    "99.8%  proc'd: 898 (33100 Gflop/s) - 898 (33000 Gflop/s) - 898 (33200 Gflop/s) - 898 (4250 Gflop/s)"
    "   errors: 0 - 0 - 0 - 0   temps: 79 C - 80 C - 79 C - 84 C\n"
    "\rdone\n\nTested 4 GPUs:\n\tGPU 0: OK\n\tGPU 1: OK\n\tGPU 2: OK\n\tGPU 3: OK\n"
)

GPUBURN_FAULTY = (
    "50.0%  proc'd: 450 (33000 Gflop/s) - 450 (32900 Gflop/s)   errors: 0 - 0   temps: 95 C - 70 C\n"
    "done\n\nTested 2 GPUs:\n\tGPU 0: FAULTY\n\tGPU 1: OK\n"
)

GPUBURN_CRASHED = "Burning for 900 seconds.\n10.0%  proc'd: 90 (33000 Gflop/s)   errors: 0   temps: 70 C\nKilled\n"

SYSBENCH = """\
sysbench 1.0.20
Number of threads: 4
Threads started!
[ 2s ] thds: 4 tps: 1234.00 qps: 0.00
CPU speed:
    events per second:  2469.13

Latency (ms):
         min:                                    1.00
General statistics:
    total time:                          30.0004s
Number of threads: 8
    events per second:  3902.50
"""


class TestStream:
    def test_rates_are_converted_from_mb_per_second(self):
        parsed = bp.parse_stream_log(STREAM_OUTPUT)
        assert parsed["triad_gbs"] == pytest.approx(244.262)
        assert set(parsed["rates_gbs"]) == {"copy", "scale", "add", "triad"}
        assert parsed["threads"] == 96
        assert parsed["array_size"] == 100000000
        assert parsed["memory_per_array"] == "762.9 MiB"
        assert parsed["validated"] is True

    def test_missing_triad_is_not_a_result(self):
        parsed = bp.parse_stream_log("Killed\n")
        assert parsed["triad_gbs"] is None
        assert parsed["validated"] is False

    @pytest.mark.parametrize("text, expected", [
        # ChannelA-DIMM0 和 "P1 CHANNEL A DIMM 0" 是同名通道的不同写法；空槽位 ChannelD 也计入
        (DMIDECODE, {"dimms": 3, "mem_type": "DDR5", "mtps": 4400, "cpu_channels": 3}),
        # 两根条、两个不含通道名的槽位：条数读得出，通道数读不出
        (DMIDECODE_NO_CHANNEL_NAME, {"dimms": 32, "mem_type": "DDR5", "mtps": 4400, "cpu_channels": None}),
    ])
    def test_dmidecode(self, text, expected):
        probe = bp.parse_dmidecode_memory(text)
        assert {key: probe[key] for key in expected} == expected

    def test_theory_uses_min_of_channels_and_dimms(self):
        theory = bp.stream_theory({"dimms": 24, "mtps": 4400, "cpu_channels": 8})
        assert theory["effective_channels"] == 8
        assert theory["theory_gbs"] == pytest.approx(281.6)   # 8 × 4400 MT/s × 8 B = 281.6 GB/s
        assert theory["note"] == "通道数 = min(CPU通道 8, 内存条数 24)"

    def test_theory_manual_override(self):
        theory = bp.stream_theory(bp.parse_dmidecode_memory(DMIDECODE_NO_CHANNEL_NAME),
                                  channels=16, mtps=4400)
        assert theory["theory_gbs"] == pytest.approx(563.2)
        assert theory["note"] == "通道数按配置指定"

    def test_theory_unknown_is_not_invented(self):
        theory = bp.stream_theory(bp.parse_dmidecode_memory(DMIDECODE_NO_CHANNEL_NAME))
        assert theory["theory_gbs"] is None
        assert theory["effective_channels"] is None

    @pytest.mark.parametrize("triad, theory, requirement, threads, verdict", [
        (500.0, 563.2, None, 96, bp.PASS),      # 88.8%
        (400.0, 563.2, None, 96, bp.WARN),      # 71%
        (300.0, 563.2, None, 96, bp.FAIL),      # 53%
        (400.0, None, None, 96, bp.UNKNOWN),    # 没有理论值：只记录
        (500.0, 352.0, 600.0, 96, bp.WARN),     # 验收要求优先于理论利用率
        (600.0, 352.0, 600.0, 96, bp.PASS),
        (500.0, 563.2, None, 1, bp.WARN),       # 单线程
        (None, 563.2, None, 96, bp.FAIL),       # 没有 Triad 结果
    ])
    def test_verdict(self, triad, theory, requirement, threads, verdict):
        assert bp.stream_verdict(triad, theory, requirement, threads)[0] == verdict


class TestCublas:
    def test_takes_last_gflops(self):
        text = "^^^^ CUDA : elapsed = 12.34 sec, Gflops = 98765.4\n^^^^ CUDA : elapsed = 12.30 sec, Gflops = 99001.2\n"
        assert bp.parse_cublas_gflops(text) == pytest.approx(99001.2)
        assert bp.parse_cublas_gflops("some other output") is None

    def test_retry_is_needed_only_without_kernel_image(self):
        assert bp.cublas_needs_p0_retry(
            "Cuda failure 'no kernel image is available for execution on the device'")
        assert not bp.cublas_needs_p0_retry("Cuda failure 'out of memory'")

    def test_outlier_cards(self):
        values = {0: 1000.0, 1: 995.0, 2: 980.0, 3: 900.0}
        assert bp.outlier_cards(values, 5.0) == {3: 900.0}
        assert bp.outlier_cards({}, 5.0) == {}


class TestNccl:
    def test_reads_columns_from_header(self):
        parsed = bp.parse_nccl_tests_log(NCCL_ALL_REDUCE)
        assert parsed["rows"] == 4
        assert parsed["valid"] is True
        assert parsed["sections"]["out-of-place"] == {
            "min_latency_us": 39.99, "max_algbw_gbs": 271.68, "max_busbw_gbs": 475.44}
        assert parsed["sections"]["in-place"]["max_busbw_gbs"] == pytest.approx(475.14)
        assert parsed["avg_busbw"] == pytest.approx(125.011)

    def test_na_in_wrong_column(self):
        parsed = bp.parse_nccl_tests_log(NCCL_ALLTOALL)
        assert parsed["rows"] == 2
        assert parsed["sections"]["in-place"]["max_busbw_gbs"] == pytest.approx(339.39)

    def test_old_single_section_format(self):
        parsed = bp.parse_nccl_tests_log(NCCL_OLD_FORMAT)
        assert parsed["rows"] == 2
        assert list(parsed["sections"]) == ["out-of-place"]
        assert parsed["sections"]["out-of-place"]["max_busbw_gbs"] == pytest.approx(477.2)

    def test_failed_run_is_invalid(self):
        parsed = bp.parse_nccl_tests_log(NCCL_FAILED)
        assert parsed["valid"] is False
        assert parsed["sections"] == {}
        assert any("NCCL failure" in line for line in parsed["errors"])


class TestSysbench:
    @pytest.mark.parametrize("cores, tiers", [
        (8, [1, 2, 4, 8]), (96, [1, 2, 4, 8, 16, 32, 64, 96]), (1, [1]),
    ])
    def test_thread_tiers_end_at_full_cores(self, cores, tiers):
        assert bp.sysbench_thread_tiers(cores) == tiers

    def test_events_per_tier(self):
        events = bp.parse_sysbench_events(SYSBENCH)
        assert events == {4: 2469.13, 8: 3902.50}
        summary = bp.sysbench_summary(events)
        assert summary["peak_eps"] == 3902.50
        assert summary["full_core_threads"] == 8

    def test_scaling_needs_single_thread_tier(self):
        assert bp.sysbench_summary({2: 200.0, 4: 400.0})["scaling"] is None
        assert bp.sysbench_summary({1: 100.0, 4: 400.0})["scaling"] == 4.0
        assert bp.sysbench_summary({}) == {}


class TestGpuburn:
    def test_reads_last_progress_line_and_summary(self):
        parsed = bp.parse_gpuburn_log(GPUBURN_OK)
        assert parsed["summary_seen"] is True
        assert parsed["tested"] == {0: "OK", 1: "OK", 2: "OK", 3: "OK"}
        assert parsed["gflops"] == {0: 33100.0, 1: 33000.0, 2: 33200.0, 3: 4250.0}
        assert parsed["max_temp"] == 84
        assert parsed["errors"] == {0: 0, 1: 0, 2: 0, 3: 0}

    def test_faulty_card_fails(self):
        parsed = bp.parse_gpuburn_log(GPUBURN_FAULTY)
        assert parsed["bad"] == [0]
        assert parsed["max_temp"] == 95
        verdict, notes = bp.gpuburn_verdict(parsed)
        assert verdict == bp.FAIL
        assert any("GPU 0" in note for note in notes)

    def test_slow_card_is_warned(self):
        parsed = bp.parse_gpuburn_log(GPUBURN_OK)
        verdict, notes = bp.gpuburn_verdict(parsed)
        assert verdict == bp.WARN
        assert any("GPU 3" in note for note in notes)

    def test_crashed_run_fails(self):
        verdict, notes = bp.gpuburn_verdict(bp.parse_gpuburn_log(GPUBURN_CRASHED))
        assert verdict == bp.FAIL
        assert "Tested" in notes[0]

    def test_healthy_run_passes(self):
        parsed = {"summary_seen": True, "tested": {0: "OK", 1: "OK"}, "gflops": {0: 1000.0, 1: 995.0},
                  "errors": {0: 0, 1: 0}, "temps": {0: 70, 1: 71}, "max_temp": 71, "bad": []}
        assert bp.gpuburn_verdict(parsed) == (bp.PASS, [])
