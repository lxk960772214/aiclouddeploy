"""
性能测试报告的数据来源之一：节点硬件信息

只执行只读命令，并把每条命令的原始输出保存下来（随压缩包带到别的机器上也能重新解析）。
解析结果用于计算理论参考值，并显示在报告的"机器配置"部分。

纯函数，不连机器；采集由 src/report/collect.py 完成。
"""

import re
from typing import Any, Dict, List, Optional

from src.utils.bench_parsers import parse_dmidecode_memory

# (文件名, 命令)。某一条失败不影响其它条：对应的信息在报告里显示为"未获取"
HARDWARE_COMMANDS = [
    ("os_release", "cat /etc/os-release"),
    ("kernel", "uname -r"),
    ("lscpu", "lscpu"),
    ("memory", "free -b"),
    # 内存条数量、类型、运行频率、通道名。需要 root；读不到时理论内存带宽按 CPU 平台的规格估算
    ("memory_dimms", "if [ \"$(id -u)\" = \"0\" ]; then dmidecode -t memory 2>&1;"
                     " else sudo -n dmidecode -t memory 2>&1; fi"),
    ("system_model", "if [ \"$(id -u)\" = \"0\" ]; then dmidecode -t system 2>&1;"
                     " else sudo -n dmidecode -t system 2>&1; fi"),
    ("gpu_list", "nvidia-smi -L"),
    ("gpu_query", "nvidia-smi --query-gpu=index,name,driver_version,compute_cap,memory.total,"
                  "power.limit,clocks.max.sm,pcie.link.gen.max,pcie.link.width.max --format=csv,noheader"),
    ("gpu_topo", "nvidia-smi topo -m"),
    ("nvlink_status", "nvidia-smi nvlink -s 2>&1"),
    ("nvlink_caps", "nvidia-smi nvlink -c -i 0 2>&1"),
    ("nvcc", "NVCC=$(test -x /usr/local/cuda/bin/nvcc && echo /usr/local/cuda/bin/nvcc || command -v nvcc);"
             " [ -n \"$NVCC\" ] && $NVCC --version | grep release | awk '{print $5,$6}'"),
    # 节点上各个 CUDA 自带的 cuBLAS 主库版本（预编译的测试程序依赖其中某一个）
    ("cuda_libs", "ls /usr/local/cuda*/lib64/libcublasLt.so.* /usr/local/cuda*/compat/lib.real/libcublasLt.so.*"
                  " 2>/dev/null | head -20"),
    ("rdma", "ibstat 2>&1 || ibv_devinfo 2>&1"),
]

GPU_QUERY_FIELDS = ["index", "name", "driver_version", "compute_cap", "memory",
                    "power_limit", "sm_clock_max", "pcie_gen_max", "pcie_link_width_max"]


def _number(text: Optional[str]) -> Optional[float]:
    found = re.search(r"-?\d+(?:\.\d+)?", text or "")
    return float(found.group(0)) if found else None


# ---------------------------------------------------------------------------
# 各条输出 → 结构化信息
# ---------------------------------------------------------------------------
def parse_os_release(text: str) -> Dict[str, Any]:
    found = re.search(r'(?m)^PRETTY_NAME="?([^"\n]+)"?', text)
    return {"os": found.group(1) if found else None}


def parse_lscpu(text: str) -> Dict[str, Any]:
    def _int(label: str) -> Optional[int]:
        found = re.search(r"(?m)^\s*%s:\s*(\d+)" % re.escape(label), text)
        return int(found.group(1)) if found else None

    found = re.search(r"(?m)^\s*Model name:\s*(.+?)\s*$", text)
    sockets, cores = _int("Socket(s)"), _int("Core(s) per socket")
    return {
        "cpu_model": found.group(1) if found else None,
        "cpus": _int("CPU(s)"),
        "sockets": sockets,
        "cores_per_socket": cores,
        "threads_per_core": _int("Thread(s) per core"),
        "numa_nodes": _int("NUMA node(s)"),
        "physical_cores": sockets * cores if sockets and cores else None,
    }


def parse_free(text: str) -> Dict[str, Any]:
    """`free -b` 的单位是字节"""
    for line in text.splitlines():
        cells = line.split()
        if len(cells) > 1 and cells[0] == "Mem:" and cells[1].isdigit():
            return {"memory_total_gb": round(int(cells[1]) / 1024 ** 3)}
    return {}


def parse_dmidecode_system(text: str) -> Dict[str, Any]:
    found = re.search(r"(?m)^\s*Manufacturer:\s*(.+?)\s*$", text)
    product = re.search(r"(?m)^\s*Product Name:\s*(.+?)\s*$", text)
    model = " ".join(part for part in (found.group(1) if found else "", product.group(1) if product else "")
                     if part and part.lower() not in ("to be filled by o.e.m.", "not specified"))
    return {"system_model": model or None}


def parse_gpu_query(text: str) -> Dict[str, Any]:
    """`nvidia-smi --query-gpu=... --format=csv,noheader` 的每一行是一张卡"""
    gpus: List[Dict[str, Any]] = []
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.split(",")]
        if len(cells) < len(GPU_QUERY_FIELDS) or not cells[0].isdigit():
            continue
        gpu = dict(zip(GPU_QUERY_FIELDS, cells))
        memory = _number(gpu.pop("memory"))               # 单位 MiB
        gpu["memory_total_gb"] = round(memory / 1024, 1) if memory is not None else None
        gpu["power_limit_w"] = _number(gpu["power_limit"])
        gpu["sm_clock_mhz"] = _number(gpu["sm_clock_max"])
        gpu["compute_cap"] = _number(gpu["compute_cap"])
        gpus.append(gpu)
    if not gpus:
        return {}
    return {"gpus": gpus, "gpu_count": len(gpus), "gpu_name": gpus[0]["name"],
            "driver_version": gpus[0]["driver_version"]}


def parse_gpu_list(text: str) -> Dict[str, Any]:
    """`nvidia-smi -L`：每行 "GPU 0: NVIDIA A100-SXM4-80GB (UUID: GPU-...)"
    在 --query-gpu 不可用（或结果为空）时，用它给出显卡型号和数量。"""
    names = re.findall(r"(?m)^GPU \d+:\s*(.+?)\s*\(", text)
    if not names:
        return {}
    return {"gpus": [{"name": name.strip()} for name in names], "gpu_count": len(names),
            "gpu_name": names[0].strip()}


def parse_gpu_topo(text: str) -> Dict[str, Any]:
    """`nvidia-smi topo -m`：每张卡所在行的前面 n 列是它到其它各卡的连接类型

    单元格形如 NV12（两卡之间有 12 条 NVLink）、PIX（同一个 PCIe 桥）、PXN、PHB、NODE、SYS；
    行、列的先后是总线顺序，不是卡的编号，所以只在"任意两卡都是 NV#"时有意义。
    """
    # 表头一行也是以 GPU0 开头的（列出各个列名），按第二列是不是 GPU1 把它排除
    rows = [cells for cells in (line.split() for line in text.splitlines())
            if cells and re.fullmatch(r"GPU\d+", cells[0])
            and not (len(cells) > 1 and re.fullmatch(r"GPU\d+", cells[1]))]
    count = len(rows)
    pairs: Dict[str, str] = {}
    for i, cells in enumerate(rows):
        for j in range(count):
            if i != j and 1 + j < len(cells):
                pairs["%d-%d" % (i, j)] = cells[1 + j]
    # 没有任何一行（命令不存在或没有显卡）时 pairs 为空，不能当成"全部两两直连"
    all_nvlink = bool(pairs) and len(pairs) == count * (count - 1) \
        and all(re.fullmatch(r"NV\d+", cell) for cell in pairs.values())
    links = [int(cell[2:]) for cell in pairs.values() if re.fullmatch(r"NV\d+", cell)]
    if not pairs:
        return {}
    return {"connection_types": sorted(set(pairs.values())),
            # 全部两两直连（NVSwitch 机型）时，取任意两卡之间最少的 NVLink 数作为每卡链路数
            "links_between_any_two": min(links) if all_nvlink else None}


def parse_nvlink_status(text: str) -> Dict[str, Any]:
    """`nvidia-smi nvlink -s`：每张卡一行 "GPU 0: <型号> (UUID: ...)"，下面每条链路一行

    驱动 580 的实际输出是 "\t Link 0: 25 GB/s"；没有起来的链路写作 "<inactive>"。
    返回每张卡起来的链路数、各卡里最少的链路数和单条链路的速率（单方向）。
    """
    connected: Dict[int, int] = {}
    speeds: List[float] = []
    current = None
    for line in text.splitlines():
        # 旧版驱动的写法是每条链一行："GPU 0: NVLink0, Connected, Peer Gpu: 1"
        legacy = re.match(r"\s*GPU\s+(\d+):\s*NVLink(\d+),\s*(\w+)", line)
        if legacy:
            if legacy.group(3).lower() == "connected":
                connected[int(legacy.group(1))] = connected.get(int(legacy.group(1)), 0) + 1
            continue
        gpu = re.match(r"\s*GPU\s+(\d+):", line)
        if gpu and "Link" not in line:
            current = int(gpu.group(1))
            continue
        link = re.match(r"\s*Link\s+\d+:\s*(.*)$", line)
        if link and "inactive" not in link.group(1).lower():
            if current is not None:
                connected[current] = connected.get(current, 0) + 1
            speed = re.search(r"([\d.]+)\s*GB/s", link.group(1))
            if speed:
                speeds.append(float(speed.group(1)))
    if not connected:
        return {}
    return {"links_connected": connected, "links_per_gpu": min(connected.values()),
            "nvlink_speed_gbs": max(speeds) if speeds else None}


def parse_nvlink_caps(text: str) -> Dict[str, Any]:
    """`nvidia-smi nvlink -c -i 0`：每条链的速率，形如 "Link 0: 25 GB/s"（单方向）"""
    speeds = [float(value) for value in re.findall(r"([\d.]+)\s*GB/s", text)]
    return {"nvlink_speed_gbs": max(speeds)} if speeds else {}


def parse_nvcc(text: str) -> Dict[str, Any]:
    found = re.search(r"(\d+\.\d+(?:\.\d+)?)", text)
    return {"cuda_version": found.group(1) if found else None}


def parse_cuda_libs(text: str) -> Dict[str, Any]:
    """路径形如 /usr/local/cuda-13.0/lib64/libcublasLt.so.13 → 这台机器上装了哪些版本的 cuBLAS"""
    versions = sorted(set(re.findall(r"libcublasLt\.so\.(\d+)", text)))
    return {"cublas_major_versions": versions}


def parse_ibstat(text: str) -> Dict[str, Any]:
    """`ibstat`：每个设备以 "CA 'mlx5_x'" 开头，下面是类型、固件、端口状态和速率"""
    devices: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in text.splitlines():
        found = re.match(r"\s*CA '([^']+)'", line)
        if found:
            current = {"name": found.group(1)}
            devices.append(current)
            continue
        if current is None:
            continue
        found = re.match(r"\s*(CA type|Firmware version|State|Rate|Link layer):\s*(\S+)", line)
        if not found:
            continue
        label, value = found.group(1), found.group(2)
        if label == "CA type":
            current["model"] = value
        elif label == "Firmware version":
            current["firmware"] = value
        elif label == "Rate":
            current["rate_gbps"] = int(value)
        elif label == "State":
            current["state"] = value
        else:
            current["link_layer"] = value

    def _of(layer: str) -> List[Dict[str, Any]]:
        return [d for d in devices if d.get("link_layer", "").lower() == layer]

    def _summary(kind: str) -> Dict[str, Any]:
        group = _of(kind)
        return {"count": len(group),
                "models": sorted(set(d.get("model", "") for d in group if d.get("model"))),
                "rate_gbps": max((d["rate_gbps"] for d in group if d.get("rate_gbps")), default=None),
                "active": sum(1 for d in group if d.get("state") == "Active")}

    if not devices:
        return {}
    return {"devices": devices, "infiniband": _summary("infiniband"), "ethernet": _summary("ethernet")}


EXIT_CODE_MARK = "##### EXIT CODE:"

_PARSERS = {
    "os_release": parse_os_release, "lscpu": parse_lscpu, "memory": parse_free,
    "system_model": parse_dmidecode_system, "gpu_list": parse_gpu_list, "gpu_query": parse_gpu_query,
    "gpu_topo": parse_gpu_topo,
    "nvlink_status": parse_nvlink_status, "nvlink_caps": parse_nvlink_caps, "nvcc": parse_nvcc,
    "cuda_libs": parse_cuda_libs, "rdma": parse_ibstat,
}


def parse_hardware(raw: Dict[str, str]) -> Dict[str, Any]:
    """把一个节点各条命令的原始输出汇总成一份结构化的硬件信息

    raw: {文件名: 原始输出}，文件名取自 HARDWARE_COMMANDS。缺少的条目不产生字段。
    """
    info: Dict[str, Any] = {}
    for name in ("kernel",) + tuple(_PARSERS):
        text = (raw.get(name) or "").strip()
        if not text or EXIT_CODE_MARK in text:
            # 没有输出，或者命令没有执行成功（文件末尾记着退出码）：这一项按"未采集"处理。
            # 不能把失败当成"查过了、没有"——例如把"nvidia-smi 没装"当成"没有 NVLink"
            continue
        parsed = {"kernel": text} if name == "kernel" else _PARSERS[name](text)
        info.update(parsed)

    dimms = parse_dmidecode_memory(raw.get("memory_dimms", ""))
    if dimms["dimms"]:
        info.update({"dimm_count": dimms["dimms"], "mem_type": dimms["mem_type"],
                     "mem_speed_mtps": dimms["mtps"], "dimm_channels": dimms["cpu_channels"]})
        # 标称频率（Speed）：和实际运行频率不同，说明内存在降频运行
        rated = [int(value) for value in re.findall(r"(?m)^\s+Speed:\s+(\d+)", raw["memory_dimms"])]
        if rated:
            info["mem_rated_mtps"] = max(rated)
    return info
