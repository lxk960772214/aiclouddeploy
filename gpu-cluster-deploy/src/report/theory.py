"""
理论参考值与验收线（纯数据 + 纯函数，不连机器）

数据取自 aicloud-platform 的 skills/tests/profiles/gpu_profiles.yaml（2026-12-23），
口径也沿用它的规定，三类数据不混用：
  理论值  厂商规格。算力是稠密（非稀疏）TFLOPS；厂商没有的不推算，报告里显示"无理论值"
  验收线  项目验收要求，判定的最高优先级
利用率阈值（实测占理论值的多少）写在 analyze.py 的各测试里，出处同样是参考项目。

两点与参考项目不同，都是针对它暴露出的问题：
  - NVLink 带宽在表里记的是双向合计值，理论单向带宽 = 表值 ÷ 2。
    参考项目的代码这样算，但它的文件头写的是"单向"，这里以代码为准，并在报告里写明口径。
  - 读不到内存条信息时，按 CPU 型号的平台规格估算内存通道数和速率，报告里注明是估算。
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# cuBLAS 的 8 种精度（cublasMatmulBench 的 -P 参数）对应的 GPU 峰值字段。
# hsh / hss 是 FP16 的两种变体，厂商不单独给出峰值，只记录实测值。
CUBLAS_PRECISIONS: Dict[str, Tuple[str, Optional[str]]] = {
    "ddd": ("FP64", "fp64"),
    "sss": ("FP32", "fp32"),
    "sss_fast_tf32": ("TF32", "tf32"),
    "hhh": ("FP16", "fp16"),
    "hsh": ("FP16（FP32 累加）", None),
    "hss": ("FP16 混合", None),
    "tst": ("BF16", "bf16"),
    "qqssq": ("FP8", "fp8"),
}
ALL_CUBLAS_MODES = list(CUBLAS_PRECISIONS)
CUBLAS_WITHOUT_FP8 = [mode for mode in ALL_CUBLAS_MODES if mode != "qqssq"]

# GPU 规格，按匹配顺序排列（型号名称包含关系：H200 必须排在 H20 前面）。
# fp32 / fp64 是非 Tensor Core 的向量算力峰值；fp16 / bf16 / fp8 是 Tensor Core 稠密算力峰值，单位 TFLOPS。
# fp64_tc 是 FP64 Tensor Core 的稠密算力峰值，只在它高于向量峰值（A100 / A800 是 2 倍）的型号上填写：
# cuBLAS 的 FP64 矩阵乘走 Tensor Core，理论峰值应该用它，否则实测会超过"理论值"。
# nvlink_gbs 是每张卡的 NVLink 双向合计带宽，None 表示没有 NVLink；mem_bw_gbs 是显存带宽。
# req 是项目验收线：GPU Burn 和 cuBLAS 的单位是 GFLOPS，NCCL 和 STREAM 的单位是 GB/s。
_GPU_PROFILE_LIST = [
    ("rtx5090", ["RTX 5090", "RTX5090"], "RTX 5090", dict(fp64=1.64, fp32=104.8, fp16=209.5, bf16=209.5, fp8=419.0,
               tf32=104.75, mem_bw_gbs=1792, nvlink_gbs=None, pcie="Gen5 x16"), ALL_CUBLAS_MODES, True, {}),
    ("rtx6000d", ["RTX 6000D", "RTX6000D", "RTX PRO 6000"], "RTX 6000D",
     dict(fp64=None, fp32=74.0, fp16=148.0, bf16=148.0, fp8=296.0, tf32=74.0, mem_bw_gbs=1398,
          nvlink_gbs=None, pcie="Gen5 x16"), ALL_CUBLAS_MODES, True, {"gpuburn_tc_gflops": 65000}),
    ("rtx4090", ["RTX 4090", "RTX4090"], "RTX 4090", dict(fp64=1.29, fp32=82.6, fp16=165.2, bf16=165.2, fp8=330.3,
               mem_bw_gbs=1008, nvlink_gbs=None, pcie="Gen4 x16"), ALL_CUBLAS_MODES, False, {}),
    ("a100", ["A100"], "A100", dict(fp64=9.7, fp64_tc=19.5, fp32=19.5, fp16=312, bf16=312, fp8=None,
             mem_bw_gbs=2039, nvlink_gbs=600, pcie="Gen4 x16"), CUBLAS_WITHOUT_FP8, False,
     {"gpuburn_tc_gflops": 140000, "nccl_allreduce_busbw_gbs": 230, "nccl_alltoall_busbw_gbs": 210,
      "cublas_bf16_gflops": 295000, "cublas_tf32_gflops": 148000, "cublas_fp32_gflops": 19000}),
    ("a800", ["A800"], "A800", dict(fp64=9.7, fp64_tc=19.5, fp32=19.5, fp16=312, bf16=312, fp8=None,
             mem_bw_gbs=2039, nvlink_gbs=400, pcie="Gen4 x16"), CUBLAS_WITHOUT_FP8, False,
     {"gpuburn_tc_gflops": 140000, "nccl_allreduce_busbw_gbs": 156, "nccl_alltoall_busbw_gbs": 150,
      "cublas_bf16_gflops": 295000, "cublas_tf32_gflops": 148000, "cublas_fp32_gflops": 19000}),
    ("h100", ["H100"], "H100", dict(fp64=34, fp32=67, fp16=990, bf16=989, fp8=1979, tf32=495, mem_bw_gbs=3352,
             nvlink_gbs=900, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"gpuburn_tc_gflops": 360000, "nccl_allreduce_busbw_gbs": 470, "nccl_alltoall_busbw_gbs": 345,
      "cublas_fp8_gflops": 1600000, "cublas_bf16_gflops": 870000, "cublas_tf32_gflops": 470000,
      "cublas_fp32_gflops": 53000}),
    ("h800", ["H800"], "H800", dict(fp64=34, fp32=67, fp16=990, bf16=989, fp8=1979, tf32=495, mem_bw_gbs=3352,
             nvlink_gbs=400, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"gpuburn_tc_gflops": 140000, "nccl_allreduce_busbw_gbs": 215, "nccl_alltoall_busbw_gbs": 165,
      "cublas_fp8_gflops": 1450000, "cublas_bf16_gflops": 790000, "cublas_tf32_gflops": 475000,
      "cublas_fp32_gflops": 53000}),
    ("h200", ["H200"], "H200", dict(fp64=34, fp32=67, fp16=990, bf16=989, fp8=1979, tf32=495, mem_bw_gbs=4800,
              nvlink_gbs=900, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"gpuburn_tc_gflops": 360000, "nccl_allreduce_busbw_gbs": 470, "nccl_alltoall_busbw_gbs": 345,
      "cublas_fp8_gflops": 1600000, "cublas_bf16_gflops": 870000, "cublas_tf32_gflops": 470000,
      "cublas_fp32_gflops": 53000}),
    ("h20", ["H20"], "H20", dict(fp64=1.0, fp32=44, fp16=148, bf16=148, fp8=296, tf32=74, mem_bw_gbs=4000,
             nvlink_gbs=900, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"gpuburn_tc_gflops": 70500, "nccl_allreduce_busbw_gbs": 470, "nccl_alltoall_busbw_gbs": 345,
      "cublas_fp8_gflops": 141000, "cublas_bf16_gflops": 70000, "cublas_tf32_gflops": 35000}),
    ("b200", ["B200"], "B200", dict(fp64=40, fp32=80, fp16=2250, bf16=2250, fp8=4500, mem_bw_gbs=8000,
              nvlink_gbs=1800, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"nccl_allreduce_busbw_gbs": 680, "nccl_alltoall_busbw_gbs": 650, "cublas_bf16_gflops": 2141000,
      "cublas_tf32_gflops": 1075000, "cublas_fp32_gflops": 66100, "stream_triad_gbs": 1200}),
    ("b300", ["B300", "GB300"], "B300", dict(fp64=1.25, fp32=75.0, fp16=None, bf16=None, fp8=None,
              mem_bw_gbs=8000, nvlink_gbs=1800, pcie="Gen5 x16"), ALL_CUBLAS_MODES, False,
     {"nccl_allreduce_busbw_gbs": 770, "nccl_alltoall_busbw_gbs": 650, "cublas_bf16_gflops": 2141000,
      "cublas_tf32_gflops": 1075000, "cublas_fp32_gflops": 66100, "stream_triad_gbs": 1200}),
]

GPU_PROFILES: List[Dict[str, Any]] = []
for _key, _names, _short, _spec, _modes, _force_p0, _req in _GPU_PROFILE_LIST:
    GPU_PROFILES.append(dict(key=_key, names=_names, short=_short, cublas_modes=_modes,
                             cublas_force_p0=_force_p0, req=_req, **_spec))

PCIE_GT_PER_LANE = {4: 16.0, 5: 32.0}      # GT/s
RING_PRIMS = ("all_reduce_perf", "all_gather_perf", "reduce_scatter_perf")
ALLTOALL_PRIMS = ("alltoall_perf",)

# GPU 温度：超过 max 不通过，超过 warn 提示（摄氏度）
GPUBURN_TEMP_WARN_C, GPUBURN_TEMP_MAX_C = 88.0, 90.0
GPUBURN_CARD_DEVIATION_PCT = 10.0
CUBLAS_CARD_DEVIATION_PCT = 5.0
CUBLAS_MIN_UTILIZATION_PCT = 60.0          # 低于它提示，低于它的一半不通过
STREAM_PASS_PCT, STREAM_WARN_PCT = 85.0, 60.0


def match_profile(gpu_name: Optional[str]) -> Optional[Dict[str, Any]]:
    """按 nvidia-smi 报告的显卡名称匹配规格（不分大小写的包含匹配，顺序见 GPU_PROFILES）

    名称里带 PCIe 的机型没有 NVLink（H100 PCIe 版保留一半）；不认识的型号返回 None。
    """
    name = (gpu_name or "").upper()
    for profile in GPU_PROFILES:
        if any(alias.upper() in name for alias in profile["names"]):
            matched = dict(profile)
            if "PCIE" in name:
                matched["nvlink_gbs"] = 600 if profile["key"] == "h100" else None
            return matched
    return None


def tf32_tflops(profile: Optional[Dict[str, Any]]) -> Optional[float]:
    """TF32 稠密算力峰值：规格表有就用，没有按 FP16 的一半算（各已知型号都符合这个关系）"""
    if not profile:
        return None
    if profile.get("tf32"):
        return float(profile["tf32"])
    return round(profile["fp16"] / 2.0, 2) if profile.get("fp16") else None


def pcie_uni_gbs(pcie: Optional[str]) -> Optional[float]:
    """PCIe 单向线速：GT/s × 通道数 × 128/130（编码开销）÷ 8，单位 GB/s"""
    found = re.search(r"Gen(\d)\s*x(\d+)", pcie or "")
    if not found or int(found.group(1)) not in PCIE_GT_PER_LANE:
        return None
    return round(PCIE_GT_PER_LANE[int(found.group(1))] * int(found.group(2)) * 128.0 / 130.0 / 8, 1)


def link_theory(profile: Optional[Dict[str, Any]], has_nvlink: Optional[bool] = None,
                measured: Optional[Tuple[int, float]] = None) -> Dict[str, Any]:
    """GPU 之间互联的理论单向带宽

    has_nvlink 取自节点上读到的拓扑（nvidia-smi topo -m / nvlink -s）：读不到 NVLink 时按 PCIe 算，
    即使规格表里这个型号带 NVLink（例如换了转接卡、链路没起来）。
    measured 是节点上读到的 (每卡链路数, 单条链路速率 GB/s)：有它时以它为准，规格表用来核对。
    """
    nvlink = profile.get("nvlink_gbs") if profile else None
    if has_nvlink is False:
        nvlink = None
    if not nvlink:
        pcie = profile.get("pcie") if profile else None
        uni = pcie_uni_gbs(pcie)
        if uni:
            return {"type": "PCIe", "uni_gbs": uni, "basis": f"PCIe {pcie} 线速（经 CPU，实测典型 60%~75%）"}
        return {"type": None, "uni_gbs": None, "basis": "显卡型号未收录，机内互联带宽未知"}
    table = round(nvlink / 2.0, 1)
    if not (measured and measured[0] and measured[1]):
        return {"type": "NVLink", "uni_gbs": table, "basis": f"NVLink 每卡 {nvlink:g} GB/s（双向合计）÷ 2"}
    links, speed = measured
    uni = round(links * speed, 1)
    if abs(uni - table) >= 1:
        basis = f"节点上读到每卡 {links} 条 NVLink × {speed:g} GB/s（规格表折算值是 {table:g} GB/s）"
    else:
        basis = f"节点上读到每卡 {links} 条 NVLink × {speed:g} GB/s（与规格表 {nvlink:g} GB/s 双向合计 ÷ 2 一致）"
    return {"type": "NVLink", "uni_gbs": uni, "basis": basis}


def nccl_theory(prim: str, link: Dict[str, Any], gpu_count: int) -> Optional[Dict[str, Any]]:
    """单机 NCCL 的理论值（口径同参考项目 nccl_theory.py）

    ring 类原语（all_reduce / all_gather / reduce_scatter）比较总线带宽，上限 ≈ 机内互联单向带宽；
    alltoall 比较算法带宽，上限 = 单向带宽 × P/(P-1)。P 是参与通信的 GPU 数。
    """
    uni = link.get("uni_gbs")
    if not uni or gpu_count < 2:
        return None
    if prim in RING_PRIMS:
        return {"metric": "busbw", "value": uni,
                "formula": f"机内互联单向带宽：{link['basis']}"}
    if prim in ALLTOALL_PRIMS:
        return {"metric": "algbw", "value": round(uni * gpu_count / (gpu_count - 1.0), 1),
                "formula": f"单向带宽 × {gpu_count}/({gpu_count}-1)：{link['basis']}"}
    return None


def gpuburn_theory(profile: Optional[Dict[str, Any]], mode: str) -> Tuple[Optional[float], str]:
    """GPU Burn 一个档位的理论峰值（TFLOPS）和口径

    dp 用 FP64 矩阵乘的峰值（有 FP64 Tensor Core 的显卡是 Tensor Core 峰值，否则是向量峰值），sp 用 FP32 向量峰值，
    tc 用 TF32 Tensor Core 峰值（gpu_burn 的 -tc 档用 FP32 数据跑 Tensor Core）。
    """
    if not profile:
        return None, "显卡型号未收录"
    if mode == "dp":
        value, kind = fp64_gemm_tflops(profile)
        return value, ("FP64 " + kind) if value is not None else kind
    if mode == "sp":
        return profile.get("fp32"), "FP32 向量算力峰值"
    if mode == "tc":
        return tf32_tflops(profile), "TF32 Tensor Core 稠密算力峰值"
    return None, "未知档位"


def fp64_gemm_tflops(profile: Optional[Dict[str, Any]]) -> Tuple[Optional[float], str]:
    """FP64 矩阵乘的理论峰值（TFLOPS）和口径（不含 "FP64" 三个字，由调用方拼在前面）

    cuBLAS 的 FP64 矩阵乘（cublasMatmulBench 的 ddd、GPU Burn 的 -d 档）在有 FP64 Tensor Core 的显卡上
    走 Tensor Core，峰值是 fp64_tc；其余显卡走向量单元，峰值是 fp64。
    """
    if profile and profile.get("fp64_tc") is not None:
        return float(profile["fp64_tc"]), "Tensor Core 稠密算力峰值"
    value = profile.get("fp64") if profile else None
    if value is not None:
        return float(value), "向量算力峰值"
    return None, "没有厂商峰值数据"


def cublas_theory(profile: Optional[Dict[str, Any]], mode: str) -> Tuple[Optional[float], str]:
    """cuBLAS 一种精度的理论峰值（TFLOPS）和口径"""
    if mode not in CUBLAS_PRECISIONS:
        return None, "未知精度"
    label, field = CUBLAS_PRECISIONS[mode]
    if not field:
        return None, f"{label} 没有单独的厂商峰值"
    if field == "tf32":
        value, kind = (tf32_tflops(profile) if profile else None), "Tensor Core 稠密算力峰值"
    elif field == "fp64":
        value, kind = fp64_gemm_tflops(profile)
    else:
        value, kind = (profile.get(field) if profile else None), "Tensor Core 稠密算力峰值"
    if value is not None:
        return float(value), f"{label} {kind}"
    return None, f"{label} 没有厂商峰值数据"


# ---------------------------------------------------------------------------
# 内存通道：读不到内存条信息时按 CPU 平台规格估算
# ---------------------------------------------------------------------------
_INTEL_SCALABLE = {   # 至强可扩展系列的代数 → (每路通道数, 最高速率 MT/s, 类型)
    1: (6, 2666, "DDR4"), 2: (6, 2933, "DDR4"), 3: (8, 3200, "DDR4"),
    4: (8, 4800, "DDR5"), 5: (8, 5600, "DDR5"), 6: (8, 6400, "DDR5"),
}


def memory_platform(cpu_model: Optional[str]) -> Optional[Dict[str, Any]]:
    """按 CPU 型号给出内存通道数（每路）、支持的最高速率和内存类型

    仅供读不到内存条信息时估算理论带宽，结果在报告里标明"估算"。认不出的 CPU 返回 None。
    """
    text = cpu_model or ""
    found = re.search(r"\bEPYC\s+(\w+)", text, re.I)
    if found:
        model = found.group(1).upper()
        table = {"1": (8, 2400, "DDR4", "Naples"), "2": (8, 3200, "DDR4", "Rome"), "3": (8, 3200, "DDR4", "Milan")}
        if model.startswith("7") and model[-1] in table:
            channels, mtps, kind, platform = table[model[-1]]
        elif model.startswith("9"):
            if model.endswith("5"):
                channels, mtps, kind, platform = 12, 6000, "DDR5", "Turin"
            else:
                channels, mtps, kind, platform = 12, 4800, "DDR5", "Genoa"
        elif model.startswith("8"):
            channels, mtps, kind, platform = 6, 4800, "DDR5", "Siena"
        elif model.startswith("4"):
            channels, mtps, kind, platform = 2, 4800, "DDR5", "AM5"
        else:
            return None
        return {"channels_per_socket": channels, "mtps": mtps, "mem_type": kind, "platform": f"AMD EPYC {platform}"}

    workstation = re.search(r"Xeon.*W-(\d)400", text, re.I)
    if workstation:
        channels = 4 if workstation.group(1) == "2" else 8
        return {"channels_per_socket": channels, "mtps": 4800, "mem_type": "DDR5", "platform": "Intel Xeon W"}

    e5 = re.search(r"E5-\d{4}\s*v(\d)", text, re.I)
    if e5:
        table = {"1": (4, 1600, "DDR3"), "2": (4, 1866, "DDR3"), "3": (4, 2133, "DDR4"), "4": (4, 2400, "DDR4")}
        if e5.group(1) in table:
            channels, mtps, kind = table[e5.group(1)]
            return {"channels_per_socket": channels, "mtps": mtps, "mem_type": kind, "platform": "Intel Xeon E5 v" + e5.group(1)}
        return None

    scalable = re.search(r"Xeon(?:\(R\))?(?:\s+(?:Gold|Silver|Platinum|Bronze))?(?:\s+\(R\))?\s+(\d{4})", text, re.I)
    if scalable:
        number = scalable.group(1)
        if number.startswith("6") and not re.search(r"Gold|Silver|Platinum|Bronze", text, re.I):
            # 第六代改用新的命名（如 Xeon 6972P），不再有 Gold / Platinum 字样
            channels = 12 if number.startswith("69") else 8
            return {"channels_per_socket": channels, "mtps": 6400, "mem_type": "DDR5", "platform": "Intel Xeon 第六代"}
        table = _INTEL_SCALABLE.get(int(number[1]))
        if table:
            return {"channels_per_socket": table[0], "mtps": table[1], "mem_type": table[2],
                    "platform": f"Intel Xeon 可扩展系列第 {int(number[1])} 代"}
    return None


# 每条通道插 2 根内存条时，平台的最高运行速率会低于内存条的标称速率。只收录查过厂商文档的平台：
# AMD EPYC 7003（技嘉《Memory Population Guidelines for AMD EPYC 7003》：1 根/通道 3200 MT/s，2 根/通道 2933 MT/s）
_TWO_DIMMS_PER_CHANNEL_MTPS = {"AMD EPYC Milan": 2933}


def memory_speed_note(hw: Dict[str, Any]) -> str:
    """内存运行频率低于内存条标称频率时的说明（写进报告的"内存"一栏）；不低返回空串"""
    speed, rated = hw.get("mem_speed_mtps"), hw.get("mem_rated_mtps")
    if not (speed and rated and rated > speed):
        return ""
    platform = memory_platform(hw.get("cpu_model")) or {}
    limit = _TWO_DIMMS_PER_CHANNEL_MTPS.get(platform.get("platform"))
    dimms, channels = hw.get("dimm_count") or 0, hw.get("dimm_channels") or 0
    if limit and channels and dimms > channels and speed >= limit:
        return "（内存条标称 %d MT/s；每条通道插 %d 根时按平台规格运行在 %d MT/s）" % (
            rated, -(-dimms // channels), speed)
    return "（标称 %d MT/s，当前运行频率低于标称值，原因待查）" % rated


def memory_theory(hw: Dict[str, Any], config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """内存理论带宽（GB/s）：通道数 × 速率 × 64 bit ÷ 8

    通道数和速率各自按下面的顺序取值，互不影响（通道数认不出来时不能用估算的速率盖掉读到的实际频率）：
        通道数：配置 stream_channels > 节点上读到的通道名（dmidecode）> CPU 平台规格
        速率：  配置 stream_mtps   > 节点上读到的运行频率（dmidecode）> CPU 平台最高速率
    通道数不超过实际内存条数：空着的通道不产生带宽。
    """
    config = config or {}
    sockets = hw.get("sockets") or 1
    dimms = hw.get("dimm_count")
    platform = memory_platform(hw.get("cpu_model"))
    estimated = False

    if config.get("stream_channels"):
        channels, channel_from = int(config["stream_channels"]), "按配置 test_packages.stream_channels"
    elif hw.get("dimm_channels"):
        channels, channel_from = hw["dimm_channels"], "取自节点上的内存条信息（dmidecode）"
    elif platform:
        channels = platform["channels_per_socket"] * sockets
        channel_from = f"按 CPU 平台规格估算（{platform['platform']}，每路 {platform['channels_per_socket']} 通道）"
        estimated = True
    else:
        channels, channel_from = None, ""
    if channels and dimms:
        channels = min(channels, dimms)          # 空着的通道不产生带宽

    if config.get("stream_mtps"):
        mtps, speed_from = int(config["stream_mtps"]), "按配置 test_packages.stream_mtps"
    elif hw.get("mem_speed_mtps"):
        mtps, speed_from = hw["mem_speed_mtps"], "取自节点上读到的运行频率（dmidecode）"
    elif platform:
        mtps, speed_from = platform["mtps"], "按 CPU 平台规格估算"
        estimated = True
    else:
        mtps, speed_from = None, ""
    kind = hw.get("mem_type") or (platform or {}).get("mem_type")

    def _source(channels, channel_from, mtps, speed_from):
        return "；".join(text for text in (
            f"通道数 {channels}（{channel_from}）" if channels else "通道数未知",
            f"运行频率 {mtps} MT/s（{speed_from}）" if mtps else "运行频率未知"))

    source = _source(channels, channel_from, mtps, speed_from)
    common = {"channels": channels, "mtps": mtps, "mem_type": kind, "source": source, "estimated": estimated}
    if channels and mtps:
        return dict(common, theory_gbs=round(channels * mtps * 64 / 8 / 1000.0, 1))
    return dict(common, theory_gbs=None)


def sysbench_scaling(cores: int, single_eps: Optional[float], peak_eps: Optional[float]) -> Optional[float]:
    """sysbench 的多线程扩展效率（%）：峰值 ÷ (单线程 × 物理核数)。CPU 整数基准没有理论值，只看扩展效率"""
    if not cores or not single_eps or not peak_eps:
        return None
    return round((peak_eps / (single_eps * cores)) * 100, 1)
