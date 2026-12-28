"""
Kdump 预留内存（crashkernel）的取值规则

step 35 与 versions.yaml 的 kdump 段共用：加载配置时校验写法，步骤里按物理内存选档、
和当前内核实际预留的大小比较。
"""

import re

# 物理内存（MB）低于左边的值时用右边的 crashkernel；都不满足用最后一项
TIERS_MB = (
    (2048, "128M"),
    (4096, "256M"),
    (16384, "512M"),
    (65536, "1024M"),
)
DEFAULT_CRASHKERNEL = "2G"

# 单个大小：数字加单位（512M、2G）。分档区间写法（如 128G-:4096M）这里不认，配置里写不了
CRASHKERNEL_RE = re.compile(r"[1-9][0-9]*[KMGkmg]")
UNIT_MIB = {"K": 1.0 / 1024, "M": 1, "G": 1024}


def crashkernel_for_memory(mem_mb):
    """按物理内存（MB）选 crashkernel，与 aicloud-platform 的 deploy step_10 一致"""
    for limit, value in TIERS_MB:
        if mem_mb < limit:
            return value
    return DEFAULT_CRASHKERNEL


def crashkernel_mib(value):
    """把 512M / 2G 这类写法换算成 MB；写法不对时抛 ValueError"""
    if not isinstance(value, str) or not CRASHKERNEL_RE.fullmatch(value):
        raise ValueError(f"crashkernel 只能写成单个大小（如 512M、2G）: {value!r}")
    return int(value[:-1]) * UNIT_MIB[value[-1].upper()]


def normalize_crashkernel(value):
    """配置里的 crashkernel：None / auto 表示按内存分档（返回 None），其余规范化成大写单位"""
    if value is None or (isinstance(value, str) and value.strip().lower() == "auto"):
        return None
    value = str(value).strip()
    crashkernel_mib(value)
    return value[:-1] + value[-1].upper()
