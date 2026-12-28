"""
性能测试输出的解析与判定（纯函数，不连机器）

口径与 aicloud-platform 的 skills/tests 里对应的测试保持一致：
STREAM（CPU 内存带宽）/ cuBLAS / NCCL-Tests / sysbench / GPU-Burn。
每种输出格式的样本都来自真实输出或工具源码，见 tests/test_bench_parsers.py。
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# PASS / WARN / FAIL / UNKNOWN 四种结论；UNKNOWN = 数据有效但没有可用的基准
PASS, WARN, FAIL, UNKNOWN = "PASS", "WARN", "FAIL", "UNKNOWN"


def outlier_cards(values: Dict[Any, float], deviation_pct: float) -> Dict[Any, float]:
    """挑出明显慢于最快那张的卡：低于最好值 × (1 - deviation_pct/100) 的都算"""
    if not values:
        return {}
    best = max(values.values())
    limit = best * (1 - deviation_pct / 100.0)
    return {card: value for card, value in values.items() if value < limit}


# ---------------------------------------------------------------------------
# STREAM
# ---------------------------------------------------------------------------
def parse_stream_log(text: str) -> Dict[str, Any]:
    """解析一次 STREAM 运行的输出

    结果表每行形如 "Copy:  230931.8  0.006987  0.006932  0.007097"，
    速率单位写在表头里（"Best Rate MB/s" 是 10^6 B/s，个别平台是 GB/s）。
    """
    header = re.search(r"Function\s+Best Rate\s+([KMGT]B/s)", text)
    unit = header.group(1) if header else "MB/s"
    scale = {"MB/s": 1e-3, "GB/s": 1.0, "KB/s": 1e-6, "TB/s": 1e3}[unit]

    rates = {m.group(1).lower(): float(m.group(2)) * scale
             for m in re.finditer(r"(Copy|Scale|Add|Triad):\s+([0-9.]+)", text)}

    def _first_int(pattern: str) -> Optional[int]:
        found = re.search(pattern, text)
        return int(found.group(1)) if found else None

    # OpenMP 版输出 requested（申请的）和 counted（实际干活的）两个数，以实际干活的为准
    threads = _first_int(r"Number of Threads counted\s*=\s*(\d+)")
    if threads is None:
        threads = _first_int(r"Number of Threads requested\s*=\s*(\d+)")
    if threads is None:
        threads = _first_int(r"Number of Threads:\s*(\d+)")
    array = re.search(r"Array size\s*=\s*(\d+)", text)
    memory = re.search(r"Memory per array\s*=\s*([0-9.]+\s*\w+)", text)

    return {
        "rates_gbs": rates,
        "triad_gbs": rates.get("triad"),
        "threads": threads,
        "array_size": int(array.group(1)) if array else None,
        "memory_per_array": memory.group(1).strip() if memory else None,
        # 各内核多次运行的耗时（秒）：平均、最快、最慢。报告的带宽按最快一次算，
        # 所以平均耗时明显更长就说明这次测试过程中机器并不稳定
        "times": {m.group(1).lower(): (float(m.group(2)), float(m.group(3)), float(m.group(4))) for m in re.finditer(
            r"(Copy|Scale|Add|Triad):\s+[0-9.]+\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)", text)},
        "unit": unit,
        # 没有这一行说明计算结果校验没通过或程序没跑完
        "validated": "Solution Validates" in text,
    }


def _channel_slot_of(locator: str) -> Optional[Tuple[str, str]]:
    """没有写 Channel 的内存条命名：最后一段是"通道字母 + 槽位号" → (通道标识, 槽位号)

    DIMM_P0_A0 / CPU0_DIMM_B1 / DIMMA1 / A1 → ("P0_A", "0") / ("CPU0_B", "1") / ("A", "1") / ("A", "1")。
    有 CPU 编号的把它并进通道标识，两路各有 A 通道时不会算成一个。
    槽位号只认一位数，字母部分只认 DIMM / MEM / MEMORY 或空：A1~A16 这种按序号编号的、
    DIMM1 这种不分通道的，都说明命名里没有通道信息，返回 None。
    """
    head, _, last = locator.upper().replace("-", "_").rpartition("_")
    found = re.fullmatch(r"(DIMM|MEM|MEMORY|)([A-Z])([0-9])", last)
    if not found:
        return None
    socket = re.search(r"(?:^|_)(P[0-9]*|CPU[0-9]+|PROC[0-9]+|SOCKET[0-9]+)(?:_|$)", head)
    return (socket.group(1) + "_" + found.group(2)) if socket else found.group(2), found.group(3)


def _memory_channels(block: str) -> Tuple[Optional[str], str]:
    """一个 Memory Device 块的 (通道标识, 槽位号)；通道名可能来自两种命名，见调用处"""
    for field in ("Locator:", "Bank Locator:"):
        found = re.search(r"(?m)^\s*%s\s*(.+)$" % re.escape(field), block)
        if not found:
            continue
        named = re.search(r"[Cc]hannel[-_ ]?([A-Za-z0-9]+)", found.group(1))
        if named:
            slot = re.search(r"(\d+)\s*$", found.group(1))
            return re.sub(r"[-_ ]", "", named.group(0)).lower(), slot.group(1) if slot else ""
        guessed = _channel_slot_of(found.group(1).strip())
        if guessed:
            return guessed
    return None, ""


def parse_dmidecode_memory(text: str) -> Dict[str, Any]:
    """从 `dmidecode -t memory` 的输出里读出内存条数、类型、运行频率、通道数

    Size 必须锚定在每个 Memory Device 块内行首的那一行：部分机器的块里还有
    Volatile Size 等多行 Size，用宽泛匹配会把条数算多。
    通道数：Locator 里写了 Channel 的直接数名字；没写的按"通道字母 + 槽位号"的命名规则数
    （见 _channel_slot_of）。空槽位也要算：通道数是主板的属性，不是已插内存条的属性。
    """
    dimms = 0
    mem_types = set()
    speeds = []
    named_channels = set()                 # 命名里写了 Channel 的
    guessed_slots: Dict[str, set] = {}     # 按命名规则认出来的：通道 → 槽位号

    for block in re.split(r"(?m)^Memory Device\s*$", text)[1:]:
        block = re.split(r"\n\s*\n", block, maxsplit=1)[0]
        channel, slot = _memory_channels(block)
        if channel:
            if slot:
                guessed_slots.setdefault(channel, set()).add(slot)
            else:
                named_channels.add(channel)
        if not re.search(r"(?m)^\s*Size:\s+\d+\s+(GB|MB|TB)\b", block):
            continue  # 空槽位（No Module Installed）
        dimms += 1
        found = re.search(r"(?m)^\s*Type:\s+(\S+)", block)
        if found:
            mem_types.add(found.group(1))
        # 优先用实际运行频率（Configured Memory Speed）：降频运行时标称值会虚高
        speed = re.search(r"Configured Memory Speed:\s*(\d+)", block)
        if speed:
            speeds.append(int(speed.group(1)))

    channels = sorted(named_channels | set(guessed_slots))
    cpu_channels = None
    if named_channels:
        cpu_channels = len(named_channels | set(guessed_slots))
    elif guessed_slots and max(len(slots) for slots in guessed_slots.values()) <= 3:
        # 一个通道最多插两三条；更多的说明这些数字不是槽位号，命名里其实没有通道信息
        capacity = sum(len(slots) for slots in guessed_slots.values())
        # 命名里没有 CPU 编号且两路的通道字母相同时（每路 A~H），条数会比"通道 × 槽位"多出一倍
        factor = -(-dimms // capacity) if 0 < capacity < dimms else 1
        cpu_channels = len(guessed_slots) * factor
    if dimms and cpu_channels:
        cpu_channels = min(cpu_channels, dimms)      # 空着的通道不产生带宽
    return {"dimms": dimms, "mem_type": "/".join(sorted(mem_types)) or None,
            "mtps": max(speeds) if speeds else None,
            "cpu_channels": cpu_channels,
            "channels": channels}


def stream_theory(probe: Dict[str, Any], channels: Optional[int] = None,
                  mtps: Optional[int] = None, dimms: Optional[int] = None,
                  cpu_channels: Optional[int] = None) -> Dict[str, Any]:
    """理论内存带宽：通道数 × MT/s × 64bit ÷ 8 ÷ 1000

    通道数 = min(CPU 通道数, 内存条数)；调用方给的参数优先于 dmidecode 探测值。
    """
    mtps = mtps or probe.get("mtps")
    dimms = dimms or probe.get("dimms")
    cpu_channels = cpu_channels or probe.get("cpu_channels")
    if channels:
        effective, note = channels, "通道数按配置指定"
    elif cpu_channels and dimms:
        effective, note = min(cpu_channels, dimms), f"通道数 = min(CPU通道 {cpu_channels}, 内存条数 {dimms})"
    else:
        effective, note = None, "通道数或频率未知，无法计算理论带宽"
    theory = round(effective * mtps * 64 / 8 / 1000.0, 1) if effective and mtps else None
    return {"dimms": dimms, "mem_type": probe.get("mem_type"), "mtps": mtps,
            "cpu_channels": cpu_channels, "effective_channels": effective,
            "theory_gbs": theory, "note": note}


def stream_verdict(triad_gbs: Optional[float], theory_gbs: Optional[float] = None,
                   requirement_gbs: Optional[float] = None,
                   threads: Optional[int] = None) -> Tuple[str, str]:
    """STREAM 结论：验收要求 > 理论利用率 > 仅记录；没有 Triad 结果直接 FAIL"""
    if triad_gbs is None:
        return FAIL, "输出里没有 Triad 结果，不能判通过"
    if requirement_gbs:
        gap = (triad_gbs - requirement_gbs) / requirement_gbs * 100
        if triad_gbs >= requirement_gbs:
            verdict, note = PASS, f"达到验收要求 {requirement_gbs:g} GB/s（{gap:+.1f}%）"
        else:
            verdict, note = WARN, f"低于验收要求 {requirement_gbs:g} GB/s（{gap:+.1f}%）"
    elif theory_gbs:
        util = triad_gbs / theory_gbs * 100
        if util >= 85:
            verdict, note = PASS, f"实测为理论带宽 {theory_gbs:g} GB/s 的 {util:.0f}%"
        elif util >= 60:
            verdict, note = WARN, (f"实测为理论带宽 {theory_gbs:g} GB/s 的 {util:.0f}%"
                                   "（核对内存通道占用与插法、运行频率、线程数）")
        else:
            verdict, note = FAIL, (f"实测仅为理论带宽 {theory_gbs:g} GB/s 的 {util:.0f}%"
                                   "（检查内存是否按通道均衡插满、BIOS 频率设置、是否单线程运行）")
    else:
        verdict, note = UNKNOWN, "理论带宽未知（读不到内存信息且未配置），只记录实测值"
    if threads == 1 and verdict in (PASS, UNKNOWN):
        verdict = WARN
        note += "；只用到 1 个线程，结果偏低"
    return verdict, note


# ---------------------------------------------------------------------------
# cuBLAS
# ---------------------------------------------------------------------------
def parse_cublas_gflops(text: str) -> Optional[float]:
    """取一次 cublasMatmulBench 输出里的算力（GFLOPS），一行有多次输出取最后一次"""
    values = re.findall(r"Gflops\s*=\s*([0-9.eE+-]+)", text)
    return float(values[-1]) if values else None


# 各精度模式在结果里的名称 → 程序里的精度代码（-P 参数）。步骤 40 写汇总文件和这里读它用的是同一份
CUBLAS_MODE_NAMES = [("FP64", "ddd"), ("FP32", "sss"), ("TF32", "sss_fast_tf32"), ("FP16(hhh)", "hhh"),
                     ("hsh", "hsh"), ("hss", "hss"), ("BF16", "tst"), ("FP8", "qqssq")]


def parse_cublas_summary(text: str) -> Dict[str, Dict[int, float]]:
    """步骤 40 的汇总文件（cublas_<主机名>.log）→ {精度代码: {卡号: 算力（GFLOPS）}}

    每行是一张卡，形如 "GPU 0 | FP64: 19407.0 | FP32: 19013.8 | …"；没有结果的项写作 N/A，不收进来。
    """
    names = dict(CUBLAS_MODE_NAMES)
    values: Dict[str, Dict[int, float]] = {}
    for line in text.splitlines():
        found = re.match(r"GPU\s+(\d+)\s*\|(.*)$", line)
        if not found:
            continue
        for name, value in re.findall(r"([^|:]+?)\s*:\s*([\d.]+)", found.group(2)):
            if name.strip() in names:
                values.setdefault(names[name.strip()], {})[int(found.group(1))] = float(value)
    return values


def cublas_needs_p0_retry(text: str) -> bool:
    """预编译的程序里没有这种 GPU 架构的代码，带上 -p=0 可以绕过"""
    return "no kernel image is available" in text


# ---------------------------------------------------------------------------
# NCCL-Tests
# ---------------------------------------------------------------------------
def _nccl_error_lines(lines: List[str]) -> List[str]:
    return [line.strip() for line in lines
            if re.search(r"(?i)error|failed|invalid argument|cuda failure|net plugin", line)
            and not line.lstrip().startswith("#")][:10]


def parse_nccl_tests_log(text: str) -> Dict[str, Any]:
    """解析一个 *_perf 的结果表

    列的含义从表头读，不按位置硬编码：不同原语的列不一样（all_reduce 多出 redop/root，
    in-place 和 out-of-place 的先后顺序也不固定）。每个数据段给出三项：
    最小时延、最大算法带宽、最大总线带宽（判定用 busbw）。
    """
    lines = text.replace("\r", "\n").split("\n")
    result: Dict[str, Any] = {"rows": 0, "sections": {}, "avg_busbw": None, "valid": False,
                              "errors": _nccl_error_lines(lines), "samples": []}

    header_index = next((i for i, line in enumerate(lines)
                         if line.lstrip("# ").split()[:2] == ["size", "count"]), None)
    if header_index is None:
        return result

    columns = [word for word in lines[header_index].lstrip("# ").split()
               if word not in ("size", "count")]
    section_count = columns.count("time")
    names = ["out-of-place"] * section_count
    # 段名写在表头上方的注释行里，按左右顺序对应各数据段
    for line in reversed(lines[max(0, header_index - 4):header_index]):
        found = sorted((line.find(name), name) for name in ("out-of-place", "in-place")
                       if line.find(name) >= 0)
        if len(found) == section_count:
            names = [name for _, name in found]
            break

    sections: Dict[str, Dict[str, List[float]]] = {
        name: {"time": [], "algbw": [], "busbw": []} for name in names}
    for line in lines[header_index + 1:]:
        tokens = line.split()
        if len(tokens) < 4 or not (tokens[0].isdigit() and tokens[1].isdigit()):
            continue  # 表头单位行、注释行、汇总行
        values, position, index = tokens[2:], 0, -1
        sample: Dict[str, Dict[str, float]] = {name: {} for name in names}
        for column in columns:
            if column == "time":
                index += 1
            if position >= len(values):
                break
            if column in ("time", "algbw", "busbw"):
                try:
                    value = float(values[position])
                except ValueError:
                    break
                sections[names[index]][column].append(value)
                sample[names[index]][column] = value
            position += 1
        else:
            result["rows"] += 1
            # 每一行的读数，按数据段保存：{消息字节数, out-of-place: {time, algbw, busbw}, in-place: {...}}
            result["samples"].append(dict({"size": int(tokens[0])}, **sample))

    for name, data in sections.items():
        result["sections"][name] = {
            "min_latency_us": min(data["time"]) if data["time"] else None,
            "max_algbw_gbs": max(data["algbw"]) if data["algbw"] else None,
            "max_busbw_gbs": max(data["busbw"]) if data["busbw"] else None,
        }
    average = re.search(r"Avg bus bandwidth\s*:\s*([0-9.]+)", text)
    if average:
        result["avg_busbw"] = float(average.group(1))

    # 每个数据段每行应有两个带宽值；少了说明表没读全，不能当有效结果
    expected = result["rows"] * section_count
    result["valid"] = (result["rows"] > 0 and
                       all(len(data["busbw"]) == result["rows"] for data in sections.values()))
    return result


def nccl_metrics_line(name: str, section: Dict[str, Optional[float]]) -> str:
    return (f"{name}: 最小时延 {section.get('min_latency_us'):g} us，"
            f"最大算法带宽 {section.get('max_algbw_gbs'):g} GB/s，"
            f"最大总线带宽 {section.get('max_busbw_gbs'):g} GB/s")


# ---------------------------------------------------------------------------
# sysbench
# ---------------------------------------------------------------------------
def sysbench_thread_tiers(cores: int) -> List[int]:
    """线程数从 1 起倍增到核数；核数不是 2 的幂时最后补一档满核"""
    tiers, threads = [], 1
    while threads < cores:
        tiers.append(threads)
        threads *= 2
    tiers.append(cores)
    return tiers


def parse_sysbench_events(text: str) -> Dict[int, float]:
    """从各线程档位的输出里取每档的 events/s（每档在统计段里只出现一次）"""
    return {int(threads): float(rate) for threads, rate in re.findall(
        r"Number of threads:\s*(\d+).*?events per second:\s*([\d.]+)", text, re.S)}


def sysbench_events_of(text: str) -> Optional[float]:
    """从一个线程档位的输出里取 events/s；这一档没有结果返回 None"""
    found = re.search(r"events per second:\s*([\d.]+)", text)
    return float(found.group(1)) if found else None


def sysbench_summary(events: Dict[int, float]) -> Dict[str, Any]:
    if not events:
        return {}
    peak_threads = max(events, key=events.get)
    return {"peak_eps": events[peak_threads], "peak_threads": peak_threads,
            "full_core_threads": max(events), "full_core_eps": events[max(events)],
            # 线程扩展比：峰值 / 单线程
            "scaling": round(events[peak_threads] / events[1], 2) if events.get(1) else None}


# ---------------------------------------------------------------------------
# GPU-Burn
# ---------------------------------------------------------------------------
def parse_gpuburn_log(text: str) -> Dict[str, Any]:
    """解析一次 gpu_burn 运行的输出

    过程行形如（\\r 分隔，取最后一次）：
      50.0%  proc'd: 450 (32745 Gflop/s) - 450 (32678 Gflop/s)   errors: 0 - 0   temps: 74 C - 74 C
    结尾是 "Tested N GPUs:" 和每卡的 "GPU x: OK / FAULTY"。
    """
    # 同一行里可能夹着 \\r 进度刷新，先按 \\r \\n 都切开
    lines = [line for line in re.split(r"[\r\n]+", text) if line.strip()]
    progress = next((line for line in reversed(lines) if "proc'd:" in line), "")
    gflops = {i: float(value) for i, value in enumerate(
        re.findall(r"\d+\s*\(\s*([\d.]+)\s*Gflop/s\s*\)", progress))}
    error_part = re.search(r"errors:(.*?)(?:temps:|$)", progress)
    errors = {i: int(value) for i, value in enumerate(re.findall(r"\d+", error_part.group(1)))} if error_part else {}
    temp_part = re.search(r"temps:(.*)$", progress)
    temps = {i: int(value) for i, value in enumerate(re.findall(r"(\d+)\s*C\b", temp_part.group(1)))} if temp_part else {}

    tested_line = next((i for i, line in enumerate(lines) if re.search(r"Tested\s+\d+\s+GPUs", line)), None)
    statuses = {}
    if tested_line is not None:
        for line in lines[tested_line + 1:]:
            found = re.match(r"\s*GPU\s+(\d+):\s*(.+?)\s*$", line)
            if found:
                statuses[int(found.group(1))] = found.group(2)
    bad = [gpu for gpu, status in statuses.items() if status.upper() != "OK"]

    return {"tested": statuses, "gflops": gflops, "errors": errors, "temps": temps,
            "max_temp": max(temps.values()) if temps else None,
            "bad": bad, "summary_seen": tested_line is not None}


def gpuburn_verdict(parsed: Dict[str, Any], temp_warn_c: float = 88,
                   temp_max_c: float = 90, deviation_pct: float = 10.0) -> Tuple[str, List[str]]:
    """GPU-Burn 结论：有每卡结论且全部 OK、没有计算错误、温度不超限才通过"""
    notes: List[str] = []
    if not parsed["summary_seen"]:
        return FAIL, ["输出里没有 \"Tested N GPUs\" 汇总，程序可能提前崩溃或被杀（显存不足、被系统杀死、编译出的程序与本机不兼容）"]
    if parsed["bad"]:
        notes.append("存在异常的卡: " + ", ".join(f"GPU {gpu}（{parsed['tested'][gpu]}）" for gpu in parsed["bad"]))
    if any(parsed["errors"].values()):
        notes.append("存在计算错误的卡: " + ", ".join(str(gpu) for gpu, count in parsed["errors"].items() if count))
    slow = outlier_cards(parsed["gflops"], deviation_pct)
    if slow:
        notes.append("算力明显偏低的卡（与最快的卡相差超过 "
                     f"{deviation_pct:g}%）: " + ", ".join(f"GPU {gpu}（{value:.0f} GFLOPS）" for gpu, value in slow.items()))

    max_temp = parsed["max_temp"]
    if max_temp is not None and max_temp >= temp_max_c:
        notes.append(f"最高温度 {max_temp} C，达到或超过 {temp_max_c:g} C 上限")
    elif max_temp is not None and max_temp > temp_warn_c:
        notes.append(f"最高温度 {max_temp} C，偏高，建议检查散热")

    if parsed["bad"] or any(parsed["errors"].values()) or (max_temp is not None and max_temp >= temp_max_c):
        return FAIL, notes
    deviating = bool(slow) or (max_temp is not None and max_temp > temp_warn_c)
    return (WARN if deviating else PASS), notes
