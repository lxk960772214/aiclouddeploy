"""
性能测试报告的分析：从一个节点的原始数据算出"实测值、理论值、利用率、结论"

输入是采集目录里一个节点的子目录（hardware/ 和 result/，见 collect.py），输出是纯数据，
排版在 render.py。判定规则沿用 aicloud-platform 的各测试解析脚本：

  NCCL        结果表必须有效；有验收线时按验收线判定，占理论值的比例只作参考
  GPU Burn    每卡结论全部 OK、没有计算错误才算有结果；温度达到 90 ℃ 不通过，超过 88 ℃ 提示；
              卡间算力偏差超过 10% 提示；tc 档平均算力低于验收线提示
  STREAM      以 Triad 为准：有验收线看验收线；否则看占理论带宽的比例
              （不低于 85% 达标，60%~85% 提示，低于 60% 不通过）
  cuBLAS      有验收线：平均算力达到为达标，否则提示；没有验收线：看占理论峰值的比例
              （不低于 60% 达标，30%~60% 提示，低于 30% 不通过）；hsh / hss 只记录；卡间偏差超过 5% 提示
  sysbench    没有理论值和验收线，只记录各线程档位的 events/s 和多线程扩展效率
"""

import os
import re
from typing import Any, Dict, List, Optional, Tuple

from src.report import hardware, theory
from src.utils import bench_parsers as bench

# 结论：bench 的 PASS / WARN / FAIL / UNKNOWN 之外，再加"不适用"和"未采集"
NA, MISSING = "NA", "MISSING"
VERDICT_LABELS = {bench.PASS: "达标", bench.WARN: "告警", bench.FAIL: "不达标",
                  bench.UNKNOWN: "仅记录", NA: "不适用", MISSING: "未采集"}
_SEVERITY = {bench.FAIL: 4, bench.WARN: 3, bench.PASS: 2, bench.UNKNOWN: 1}

TEST_TITLES = {"nccl": "NCCL 单机多卡", "gpuburn": "GPU Burn", "stream": "STREAM 内存带宽",
               "cublas": "cuBLAS 矩阵乘", "sysbench": "sysbench CPU"}

NCCL_ITEMS = {"all_reduce_perf": "all_reduce", "all_gather_perf": "all_gather",
              "alltoall_perf": "alltoall", "reduce_scatter_perf": "reduce_scatter"}
METRIC_LABELS = {"busbw": "总线带宽", "algbw": "算法带宽"}
GPUBURN_MODE_LABELS = {"dp": "双精度", "sp": "单精度", "tc": "Tensor Core"}
GPUBURN_FLAGS = {"dp": "参数 -d", "sp": "不带参数", "tc": "参数 -tc"}
CUBLAS_REQ_KEYS = {"ddd": "cublas_fp64_gflops", "sss": "cublas_fp32_gflops",
                   "sss_fast_tf32": "cublas_tf32_gflops", "tst": "cublas_bf16_gflops",
                   "qqssq": "cublas_fp8_gflops"}
# cuBLAS 的每卡原始文件。2026-12-24 起步骤 40 写成 cublas_<模式>_gpu<N>[_retry]_<主机名>.log（各节点并行测试，
# 共用的日志目录里不能同名）；更早的不带主机名，第 4 组为 None
CUBLAS_RAW_LOG = re.compile(r"^cublas_(\w+?)_gpu(\d+)(_retry)?(?:_([^\s_]+))?\.log$")
LOAD_ERROR = re.compile(r"error while loading shared libraries:\s*([\w.+-]+)")
# 结果文件名里带主机名的那些：各测试步骤都把结果写成 "<前缀>_<主机名>.log"（主机名里没有下划线）。
# cuBLAS 的每卡原始文件（CUBLAS_RAW_LOG）由 hostname_of 单独识别
HOSTNAME_FILE = re.compile(r"^(?:\w+_perf(?:_(?:ring|tree))?|gpuburn(?:_(?:dp|sp|tc))?|stream(?:_summary)?"
                           r"|sysbench|cublas)_([^\s_]+)\.log$")


def worst(verdicts: List[str]) -> str:
    """几个结论里取最差的；一个都没有算"未采集\""""
    return max((v for v in verdicts if v in _SEVERITY), key=_SEVERITY.get, default=MISSING)


def join(*parts: str) -> str:
    return "；".join(part for part in parts if part)


def card_deviation(values: List[float]) -> Optional[float]:
    """卡间偏差：(最快 − 最慢) ÷ 最快，百分数"""
    if len(values) < 2 or max(values) <= 0:
        return None
    return round((max(values) - min(values)) / max(values) * 100.0, 1)


def _row(item: str, measured=None, unit: str = "", theory=None, basis: str = "",
         requirement=None, line: str = "", verdict: str = bench.UNKNOWN, note: str = "",
         extra: Optional[Dict[str, Any]] = None, text: str = "", key: bool = False) -> Dict[str, Any]:
    utilization = None
    if measured is not None and theory:
        utilization = round(measured / theory * 100.0, 1)      # 实测可以高于理论值，不截断
    return {"item": item, "measured": measured, "unit": unit, "theory": theory, "basis": basis,
            "utilization": utilization, "requirement": requirement, "line": line,
            "verdict": verdict, "note": note, "extra": extra or {}, "text": text, "key": key}


# ---------------------------------------------------------------------------
# 读取一个节点的采集结果
# ---------------------------------------------------------------------------
def load_node(node_dir: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """读取一个节点的采集结果。返回 (硬件命令的原始输出, 测试结果文件)，键分别是命令名和文件名"""
    raw, logs = {}, {}
    for base, target in (("hardware", raw), ("result", logs)):
        folder = os.path.join(node_dir, base)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as handle:
                    target[name[:-4] if base == "hardware" else name] = handle.read()
    return raw, logs


def hostname_of(name: str) -> Optional[str]:
    """一个结果文件名里的主机名；文件名里不带主机名的返回 None"""
    raw = CUBLAS_RAW_LOG.match(name)
    if raw:
        return raw.group(4)
    found = HOSTNAME_FILE.match(name)
    return found.group(1) if found else None


def split_logs(logs: Dict[str, str], hostname: str) -> Tuple[Dict[str, str], List[str]]:
    """把一个节点的结果文件分成 (属于这台节点的, 文件名里带别的主机名的)

    结果目录是多台节点共用（也在节点改主机名之后继续沿用）的，里面会留着别的主机名的结果文件。
    一个测试在一次运行里只写一份结果文件，分析时读到两份就只能取其中一份，取错了报告就是错的，
    所以文件名里带别的主机名的不交给分析。不知道主机名（hostname 为空）时全部保留。
    """
    own: Dict[str, str] = {}
    others: List[str] = []
    for name, text in logs.items():
        owner = hostname_of(name)
        if hostname and owner and owner != hostname:
            others.append(name)
        else:
            own[name] = text
    return own, sorted(others)


def node_profile(raw: Dict[str, str], logs: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Dict[str, Any]]:
    """(硬件信息, 显卡规格, 机内互联的理论参数)

    没有硬件信息时（只有手工拷来的结果文件），显卡型号和数量从测试日志的内容里认。
    """
    hw = hardware.parse_hardware(raw)
    text = "\n".join((log for log in (logs or {}).values() if "NVIDIA" in log))[:200000]
    if not hw.get("gpu_name"):
        device_lines = [line.upper() for line in text.splitlines() if "NVIDIA" in line.upper()]
        for known in theory.GPU_PROFILES:
            for line in device_lines:
                found_name = next((re.search(re.escape(alias.upper()) + r"[\w\-]*", line) for alias in known["names"]
                                   if alias.upper() in line), None)
                if found_name:
                    hw["gpu_name"] = found_name.group(0)
                    break
            if hw.get("gpu_name"):
                break
    if not hw.get("gpu_count") and raw.get("gpu_list"):
        hw["gpu_count"] = len([line for line in raw["gpu_list"].splitlines() if line.startswith("GPU ")])
    if not hw.get("gpu_count"):
        found = re.search(r"nGpus\s+(\d+)", text) or re.search(r"Tested\s+(\d+)\s+GPUs", text)
        hw["gpu_count"] = int(found.group(1)) if found else len(re.findall(r"GPU \d+:\s*NVIDIA", text))
    detected = [key for key in ("links_between_any_two", "links_per_gpu") if key in hw]
    # 两条命令都没有产出（例如驱动没有 nvlink 子命令）时无法判断，按规格表处理
    has_nvlink = bool(any(hw[key] for key in detected)) if detected else None
    measured = None
    if hw.get("links_per_gpu") and hw.get("nvlink_speed_gbs"):
        measured = (hw["links_per_gpu"], hw["nvlink_speed_gbs"])
    profile = theory.match_profile(hw.get("gpu_name"))
    return hw, profile, theory.link_theory(profile, has_nvlink, measured)


def describe_hardware(hw: Dict[str, Any], link: Dict[str, Any]) -> List[Tuple[str, str]]:
    """报告"机器配置"表的行：(部件, 规格)"""
    rows: List[Tuple[str, str]] = []
    if hw.get("system_model"):
        rows.append(("机型", hw["system_model"]))
    if hw.get("cpu_model"):
        if hw.get("physical_cores"):
            cpu = "%s，%d 路 × %d 核 = %d 物理核" % (hw["cpu_model"], hw["sockets"], hw["cores_per_socket"],
                                                   hw["physical_cores"])
            if hw.get("cpus") and hw["cpus"] != hw["physical_cores"]:
                cpu += "（%d 线程）" % hw["cpus"]
        else:
            cpu = hw["cpu_model"]
        if hw.get("numa_nodes"):
            cpu += "，%d 个 NUMA 节点" % hw["numa_nodes"]
        rows.append(("CPU", cpu))
    if hw.get("memory_total_gb"):
        memory = "%d GB" % hw["memory_total_gb"]
        if hw.get("dimm_count"):
            memory += "（%d 条 %s）" % (hw["dimm_count"], hw.get("mem_type") or "内存")
            if hw.get("mem_speed_mtps"):
                memory += "，运行频率 %d MT/s" % hw["mem_speed_mtps"]
                memory += theory.memory_speed_note(hw)
        else:
            memory += "（内存条信息未读取，需要 root 权限）"
        rows.append(("内存", memory))
    if hw.get("gpu_count"):
        gpu = [ "%d × %s" % (hw["gpu_count"], hw.get("gpu_name")) ]
        cards = (hw.get("gpus") or [{}])[0]
        if cards.get("memory_total_gb"):
            gpu.append("单卡显存 %g GB" % cards["memory_total_gb"])
        if link.get("type"):
            gpu.append("卡间互联 %s" % link["type"])
        rows.append(("GPU", "，".join(gpu)))
        if hw.get("links_per_gpu"):
            link_text = "每卡 %d 条链路已连通" % hw["links_per_gpu"]
            if hw.get("nvlink_speed_gbs"):
                link_text += "，每条单向 %g GB/s" % hw["nvlink_speed_gbs"]
            rows.append(("NVLink", link_text))
        elif hw.get("connection_types"):
            rows.append(("卡间拓扑", "、".join(hw["connection_types"])))
    software = []
    if hw.get("driver_version"):
        software.append("驱动 %s" % hw["driver_version"])
    if hw.get("cuda_version"):
        software.append("CUDA %s" % hw["cuda_version"])
    if software:
        rows.append(("NVIDIA 软件", "，".join(software)))
    for field, title in (("infiniband", "InfiniBand 网卡"), ("ethernet", "以太网卡")):
        group = hw.get(field) or {}
        if group.get("count"):
            text = "%d 口 × %s Gbps %s" % (group["count"], ("%g" % group["rate_gbps"]) if group["rate_gbps"] else "?",
                                           "InfiniBand" if field == "infiniband" else "以太网")
            if group.get("models"):
                text += "（%s）" % "、".join(group["models"])
            if group["active"] != group["count"]:
                text += "，%d 口未激活" % (group["count"] - group["active"])
            rows.append((title, text))
    if hw.get("os") or hw.get("kernel"):
        rows.append(("操作系统", "，".join(part for part in (hw.get("os"), "内核 " + hw["kernel"] if hw.get("kernel") else "")
                                         if part)))
    return rows


# ---------------------------------------------------------------------------
# NCCL 单机
# ---------------------------------------------------------------------------
def _nccl_log(name: str, hostname: str = "") -> Optional[Tuple[str, str]]:
    """结果文件名 → (原语, 算法)

    步骤 41 的结果文件名是 "<原语>_<主机名>.log" 或 "<原语>_<算法>_<主机名>.log"；
    显卡配对测试的文件（原语_pair_…）等其它文件返回 None。
    """
    base = name[:-4] if name.endswith(".log") else name
    for item, short in NCCL_ITEMS.items():
        if not base.startswith(item + "_"):
            continue
        rest = base[len(item) + 1:]
        if hostname:
            # 知道主机名时文件名必须以它结尾：文件名里是别的主机名的，不能当成这台节点的结果
            if not rest.endswith(hostname):
                return None
            rest = rest[:-len(hostname)].rstrip("_") or "default"
        else:
            # 不知道主机名时，只认开头就是算法名的情况
            rest = "default" if rest.split("_", 1)[0] not in ("ring", "tree") else rest.split("_", 1)[0]
        if rest in ("default", "ring", "tree"):
            return short, rest
    return None


def analyze_nccl(logs: Dict[str, str], link: Dict[str, Any], gpu_count: int,
                 req: Dict[str, Any], hostname: str = "") -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    sweeps: Dict[str, Any] = {}
    found = {key: text for key, text in ((_nccl_log(name, hostname), text) for name, text in logs.items()) if key}
    if not found:
        return {"found": False, "rows": []}

    for (prim, algo), text in sorted(found.items()):
        parsed = bench.parse_nccl_tests_log(text)
        label = prim + ("（Ring 算法）" if algo != "default" else "")
        out = (parsed.get("sections") or {}).get("out-of-place") or {}
        if not parsed.get("valid"):
            rows.append(_row("%s 总线带宽" % label, unit="GB/s", verdict=bench.FAIL,
                             note=join("结果表不完整", *parsed.get("errors")[:3])))
            continue
        sweeps["%s_%s" % (prim, algo)] = parsed["samples"]
        rows.append(_row("%s 最小时延（8 字节消息）" % label, out.get("min_latency_us"), "us"))
        theory_value = theory.nccl_theory(prim + "_perf", link, gpu_count)
        # alltoall 的理论值是算法带宽，验收线是总线带宽，两个口径各占一行
        metrics = ["busbw"] if prim != "alltoall" else ["algbw", "busbw"]
        for metric in metrics:
            measured = out.get("max_%s_gbs" % metric)
            value, basis = (theory_value["value"], theory_value["formula"]) if theory_value and theory_value["metric"] == metric else (None, "")
            requirement = (req.get("nccl_allreduce_busbw_gbs" if prim == "all_reduce" else "nccl_alltoall_busbw_gbs")
                           if prim in ("all_reduce", "alltoall") and metric == "busbw" else None)
            verdict, note, line = bench.UNKNOWN, "", ""
            if requirement:
                line = "≥ %g GB/s（验收线）" % requirement
                if measured is None:
                    verdict, note = bench.FAIL, "没有读到结果"
                else:
                    gap = (measured - requirement) / requirement * 100.0
                    verdict = bench.PASS if gap >= 0 else bench.FAIL
                    note = "%s验收线 %.1f%%" % ("高于" if gap >= 0 else "低于", abs(gap))
            else:
                line = "只记录（没有验收线）" if not value else "无验收线；理论值仅供参考"
            rows.append(_row("%s %s" % (label, METRIC_LABELS[metric]), measured, "GB/s", value, basis,
                             requirement, line, verdict, note, key=(algo == "default" and bool(value))))
    return {"found": True, "rows": rows, "sweeps": sweeps}


# ---------------------------------------------------------------------------
# GPU Burn
# ---------------------------------------------------------------------------
def analyze_gpuburn(logs: Dict[str, str], profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    per_gpu: Dict[str, Dict[int, float]] = {}
    req = (profile or {}).get("req", {})
    found = {}
    for name, text in logs.items():
        match = re.match(r"gpuburn_(dp|sp|tc)_.+\.log$", name)
        if match:
            found[match.group(1)] = text
    if not found:
        return {"found": False, "rows": []}

    for mode in ("dp", "sp", "tc"):
        label = "GPU Burn %s档（%s）" % (GPUBURN_MODE_LABELS[mode], GPUBURN_FLAGS[mode])
        if mode not in found:
            rows.append(_row(label, verdict=MISSING, note="这一次没有运行这一档"))
            continue
        parsed = bench.parse_gpuburn_log(found[mode])
        verdict, notes = bench.gpuburn_verdict(parsed, theory.GPUBURN_TEMP_WARN_C, theory.GPUBURN_TEMP_MAX_C)
        tested = parsed["tested"]
        per_gpu[mode] = parsed["gflops"]
        rows.append(_row(label + " 稳定性", line="全部 OK，没有计算错误", verdict=verdict, note=join(*notes),
                         text=("%d/%d 张卡 OK" % (len(tested) - len(parsed["bad"]), len(tested))) if tested else "没有每卡结论"))
        rows.append(_row(label + " 最高温度", parsed["max_temp"], "℃", line="低于 90 ℃（超过 88 ℃ 提示）",
                         verdict=verdict, note=join(*[n for n in notes if "温度" in n])))

        values = [v for v in parsed["gflops"].values() if v]
        avg = sum(values) / len(values) if values else None
        peak, basis = theory.gpuburn_theory(profile, mode)
        req_gflops = req.get("gpuburn_tc_gflops") if mode == "tc" else None
        perf_verdict, note = bench.UNKNOWN, ""
        if not avg:
            perf_verdict, note = bench.FAIL, "没有读到每卡算力"
        elif req_gflops:
            gap = (avg - req_gflops) / req_gflops * 100.0
            perf_verdict = bench.PASS if gap >= 0 else bench.WARN
            note = "%s验收线 %.1f%%" % ("高于" if gap >= 0 else "低于", abs(gap))
        deviation = card_deviation(values)
        if deviation is not None and deviation > theory.GPUBURN_CARD_DEVIATION_PCT:
            slow = bench.outlier_cards(parsed["gflops"], theory.GPUBURN_CARD_DEVIATION_PCT)
            note = join(note, "卡间偏差 %.1f%%，偏慢的卡: %s" % (deviation, "、".join("GPU %d" % g for g in slow)))
            if perf_verdict == bench.PASS:
                perf_verdict = bench.WARN
        rows.append(_row(label + " 平均算力", avg / 1000.0 if avg is not None else None, "TFLOPS", peak, basis,
                         req_gflops / 1000.0 if req_gflops else None,
                         "≥ %g TFLOPS（验收线）" % (req_gflops / 1000.0) if req_gflops else "没有验收线，只记录",
                         perf_verdict, note, key=(mode == "tc")))
    return {"found": True, "rows": rows, "per_gpu": per_gpu}


# ---------------------------------------------------------------------------
# STREAM
# ---------------------------------------------------------------------------
STREAM_UNSTABLE_RATIO = 2.0       # 平均耗时超过最快一次的这么多倍，认为这次测试不稳定
STREAM_SCALE_COPY_RATIO = 0.85    # Scale 低于 Copy 的这个比例，视为异常


def _stream_stability_note(times: Dict[str, Tuple[float, float, float]]) -> str:
    """各次运行的耗时相差很大时，说明这次测试不稳定，返回写进报告的说明；正常时返回空串

    STREAM 报告的是最快一次的带宽。正常情况下同一内核各次运行的耗时接近；平均耗时远大于最快一次，
    说明测试期间机器上有其它负载在争用内存带宽或 CPU，或 CPU 频率没有稳定下来。
    """
    unstable = []
    for kernel in ("copy", "scale", "add", "triad"):
        avg, fastest, _slowest = times.get(kernel, (0.0, 0.0, 0.0))
        if fastest and avg > fastest * STREAM_UNSTABLE_RATIO:
            unstable.append("%s 最快 %.1f ms、平均 %.1f ms" % (kernel.capitalize(), fastest * 1000.0, avg * 1000.0))
    if not unstable:
        return ""
    return ("各次运行的耗时相差很大（%s），测试期间机器上可能有其它负载，或 CPU 频率没有稳定；"
            "报告里是其中最快一次的数值，建议在机器空闲时复测" % "；".join(unstable))


def _stream_scale_note(rates: Dict[str, float]) -> str:
    """Scale 与 Copy 读写的字节数完全相同，两者的带宽应当接近"""
    copy, scale = rates.get("copy"), rates.get("scale")
    if not (copy and scale and scale < copy * STREAM_SCALE_COPY_RATIO):
        return ""
    return ("Scale 与 Copy 读写的字节数相同，正常情况下两者接近；这次 Scale 只有 Copy 的 %.0f%%，属于异常"
            % (scale / copy * 100.0))


def analyze_stream(logs: Dict[str, str], hw: Dict[str, Any], config: Dict[str, Any],
                   req: Dict[str, Any]) -> Dict[str, Any]:
    raw = next((text for name, text in logs.items() if re.match(r"stream_(?!summary_).+\.log$", name)), None)
    summary = next((text for name, text in logs.items() if name.startswith("stream_summary_")), None)
    if raw is None and summary is None:
        return {"found": False, "rows": []}
    times: Dict[str, Tuple[float, float, float]] = {}
    if raw is not None:
        parsed = bench.parse_stream_log(raw)
        rates, threads = parsed["rates_gbs"], parsed["threads"]
        times = parsed["times"]
    else:
        # 步骤 46 在节点上另存的汇总文件（原始输出没有采集到时用它）
        rates = {k.lower(): float(v) for k, v in re.findall(r"(Copy|Scale|Add|Triad)=([\d.]+)", summary or "")}
        found = re.search(r"STREAM Threads:\s*(\d+)", summary or "")
        threads = int(found.group(1)) if found else None
    memory = theory.memory_theory(hw, config)
    requirement = req.get("stream_triad_gbs")
    verdict, note = bench.stream_verdict(rates.get("triad"), memory["theory_gbs"], requirement, threads)
    if requirement:
        line = "≥ %g GB/s（验收线）" % requirement
    elif memory["theory_gbs"]:
        line = "不低于理论带宽的 85%（60%~85% 提示，低于 60% 不通过）"
    else:
        line = "理论带宽未知，只记录"
    # 两条与理论值无关的一致性检查，结论里写不写理论值都要做；单独留给口径切换（customer.py）使用
    stability_note, scale_note = _stream_stability_note(times), _stream_scale_note(rates)
    rows = [_row("STREAM Triad", rates.get("triad"), "GB/s", memory["theory_gbs"], memory["source"],
                 requirement, line, verdict, join(note, stability_note), key=True)]
    for kernel, name in (("copy", "Copy"), ("scale", "Scale"), ("add", "Add")):
        if kernel not in rates:
            continue
        # 这三项不参与判定：它们每个元素读写的字节数与 Triad 不同，和理论带宽的比值没有可比性，改为和 Triad 比
        share = "相当于 Triad 的 %.0f%%" % (rates[kernel] / rates["triad"] * 100.0) if rates.get("triad") else ""
        verdict, line, problem = bench.UNKNOWN, "只记录", ""
        if kernel == "scale" and scale_note:
            # Scale 与 Copy 本应接近：差得多说明这次的测量或这台机器有问题，提请关注（不代表 Triad 不达标）
            verdict, line, problem = bench.WARN, "只记录；Scale 应与 Copy 接近，相差大时提示", scale_note
        rows.append(_row("STREAM %s（只记录）" % name, rates[kernel], "GB/s", line=line,
                         verdict=verdict, note=join(share, problem)))
    return {"found": True, "rows": rows, "memory": memory, "threads": threads,
            "stability_note": stability_note, "scale_note": scale_note}


# ---------------------------------------------------------------------------
# cuBLAS
# ---------------------------------------------------------------------------
def analyze_cublas(logs: Dict[str, str], profile: Optional[Dict[str, Any]], hw: Dict[str, Any],
                   summary: Optional[str] = None) -> Dict[str, Any]:
    values: Dict[str, Dict[int, Optional[float]]] = {}
    missing_libs: List[str] = []
    for name, text in logs.items():
        match = CUBLAS_RAW_LOG.match(name)
        if not match:
            continue
        mode, gpu = match.group(1), int(match.group(2))
        values.setdefault(mode, {})
        got = bench.parse_cublas_gflops(text)
        if got is not None or gpu not in values[mode]:
            values[mode][gpu] = got
        missing = LOAD_ERROR.search(text)
        if missing and missing.group(1) not in missing_libs:
            missing_libs.append(missing.group(1))
    # 2026-12-24 之前每卡的原始文件不带主机名，多台节点共用一个结果目录时，留下的是最后写入的那台节点的数值。
    # 步骤 40 另存的汇总文件 cublas_<主机名>.log 只属于写出它的节点：有汇总文件时数值仍以它为准，
    # 原始文件只用来看程序有没有因为缺库而没能运行
    summarized = bench.parse_cublas_summary(summary) if summary else {}
    if summarized:
        values = {mode: {gpu: summarized.get(mode, {}).get(gpu) for gpu in per_gpu}
                  for mode, per_gpu in values.items()}
        for mode, per_gpu in summarized.items():
            values.setdefault(mode, {}).update(per_gpu)
    if not values:
        return {"found": False, "rows": [], "missing_libs": []}

    modes = (profile or {}).get("cublas_modes") or theory.ALL_CUBLAS_MODES
    req = (profile or {}).get("req", {})
    gpu_count = hw.get("gpu_count") or 0
    rows: List[Dict[str, Any]] = []
    for mode in theory.ALL_CUBLAS_MODES:
        label = theory.CUBLAS_PRECISIONS[mode][0]
        item = "cuBLAS %s（%s）" % (label, mode)
        if mode not in modes:
            rows.append(_row(item, verdict=NA, note="这型 GPU 不支持这种精度，按规格表不测试"))
            continue
        if mode not in values:
            rows.append(_row(item, verdict=MISSING, note="这一次没有运行这种精度"))
            continue
        got = {gpu: value for gpu, value in values[mode].items() if value is not None}
        per_card = list(got.values())
        avg = sum(per_card) / len(per_card) if per_card else None
        peak, basis = theory.cublas_theory(profile, mode)
        requirement = req.get(CUBLAS_REQ_KEYS.get(mode, ""))
        verdict, note = bench.UNKNOWN, ""
        if avg is None:
            reason = join(*(["程序无法加载（缺少 %s）" % lib for lib in missing_libs]))
            verdict, note = bench.FAIL, reason or "没有读到算力结果"
        elif requirement:
            gap = (avg - requirement) / requirement * 100.0
            verdict = bench.PASS if gap >= 0 else bench.WARN
            note = "%s验收线 %.1f%%" % ("高于" if gap >= 0 else "低于", abs(gap))
        elif peak:
            ratio = avg / (peak * 1000.0) * 100.0
            verdict = bench.PASS if ratio >= 60 else (bench.WARN if ratio >= 30 else bench.FAIL)
            note = "占理论峰值的 %.1f%%" % ratio
        deviation = card_deviation(per_card)
        if deviation is not None and deviation > theory.CUBLAS_CARD_DEVIATION_PCT:
            slow = bench.outlier_cards(got, theory.CUBLAS_CARD_DEVIATION_PCT)
            note = join(note, "卡间偏差 %.1f%%，偏慢的卡: %s" % (deviation, "、".join("GPU %d" % g for g in slow)))
            if verdict == bench.PASS:
                verdict = bench.WARN
        if gpu_count and len(per_card) < gpu_count:
            note = join(note, "%d 张卡里只有 %d 张有结果" % (max(gpu_count, len(values[mode])), len(per_card)))
            if verdict == bench.PASS:
                verdict = bench.WARN
        if requirement:
            line = "≥ %g TFLOPS（验收线）" % (requirement / 1000.0)
        elif peak:
            line = "不低于理论峰值的 60%（30%~60% 提示，低于 30% 不通过）"
        else:
            line = "没有验收线和理论峰值，只记录"
        rows.append(_row(item, avg / 1000.0 if avg is not None else None, "TFLOPS", peak, basis,
                         requirement / 1000.0 if requirement else None, line, verdict, note,
                         extra={"per_gpu": got, "min": min(per_card) if per_card else None,
                                "max": max(per_card) if per_card else None}, key=(mode == "tst")))
    return {"found": True, "rows": rows, "missing_libs": missing_libs, "gpu_count": gpu_count}


# ---------------------------------------------------------------------------
# sysbench
# ---------------------------------------------------------------------------
def analyze_sysbench(logs: Dict[str, str], hw: Dict[str, Any]) -> Dict[str, Any]:
    text = next((value for name, value in logs.items() if re.match(r"sysbench_.+\.log$", name)), None)
    if text is None:
        return {"found": False, "rows": []}
    # 步骤 43 存的结果文件每档一行："线程数: N | events per second:  X, ..."
    tiers = [(int(threads), float(rate)) for threads, rate in re.findall(
        r"线程数:\s*(\d+)\s*\|.*?events per second:\s*([\d.]+)", text)]
    if not tiers:
        # 原始输出："Number of threads: N" 到 "events per second: X" 为一档
        tiers = sorted(bench.parse_sysbench_events(text).items())
    if not tiers:
        return {"found": True, "rows": [_row("sysbench CPU", verdict=bench.FAIL, note="结果文件里没有读到 events/s")], "tiers": []}
    single = dict(tiers).get(1)
    peak_threads, peak = max(tiers, key=lambda tier: tier[1])
    cores = hw.get("physical_cores") or hw.get("cpus") or 0
    scaling = theory.sysbench_scaling(cores, single, peak)
    note = ""
    if scaling is not None and scaling < 85:
        note = "峰值没有随线程数线性增长，可以关注 CPU 主频策略、功耗墙和 NUMA 分布"
    rows = [_row("sysbench 单线程", single, "events/s", line="没有理论值和验收线，只记录"),
            _row("sysbench 峰值（%d 线程）" % peak_threads, peak, "events/s", line="没有理论值和验收线，只记录", key=True),
            _row("sysbench 多线程扩展效率", scaling, "%", line="峰值 ÷（单线程 × 物理核数），只记录", note=note)]
    return {"found": True, "rows": rows, "tiers": tiers}


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def collect_issues(tests: Dict[str, Dict[str, Any]]) -> List[str]:
    """把各测试里不通过、告警和缺数据的项列成"问题与建议\""""
    issues: List[str] = []
    for key in TEST_TITLES:
        result = tests.get(key) or {}
        if not result.get("found"):
            issues.append("%s：本次没有测试结果（没有运行，或者结果文件没有采集到）" % TEST_TITLES[key])
            continue
        flagged = [row for row in result.get("rows", []) if row["verdict"] in (bench.FAIL, bench.WARN)]
        if not flagged:
            continue
        for row in flagged:
            detail = join(row["note"], row["line"] and "判定依据：%s" % row["line"])
            issues.append("%s · %s：%s" % (TEST_TITLES[key], row["item"], detail or VERDICT_LABELS[row["verdict"]]))
    return issues


def analyze_node(raw: Dict[str, str], logs: Dict[str, str], config: Optional[Dict[str, Any]] = None,
                 hostname: str = "") -> Dict[str, Any]:
    """一个节点的完整分析结果；hostname 是结果文件名里的主机名部分"""
    # 只用这台节点自己的结果文件：共用结果目录里别的主机名（含这台节点改主机名之前）的文件不参与分析
    logs, others = split_logs(logs, hostname)
    hw, profile, link = node_profile(raw, logs)
    req = (profile or {}).get("req", {})
    tests = {
        "nccl": analyze_nccl(logs, link, hw.get("gpu_count") or 0, req, hostname),
        "gpuburn": analyze_gpuburn(logs, profile),
        "stream": analyze_stream(logs, hw, config or {}, req),
        "cublas": analyze_cublas(logs, profile, hw, logs.get("cublas_%s.log" % hostname) if hostname else None),
        "sysbench": analyze_sysbench(logs, hw),
    }
    for result in tests.values():
        result["verdict"] = worst([row["verdict"] for row in result.get("rows", [])]) if result.get("found") else MISSING
    return {"hardware": describe_hardware(hw, link), "hw": hw, "profile": profile, "link": link,
            "tests": tests, "issues": collect_issues(tests), "other_host_files": others}
