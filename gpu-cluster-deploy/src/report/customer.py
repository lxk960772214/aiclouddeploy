"""
客户口径的性能测试报告：结论由实测值与参照数据的差距得出，报告里只列实测值和结论

内部口径（analyze.py）把每台节点的实测值与厂商理论值、项目验收线比较。这些数据不对外，所以给客户看的
报告换一种判法：看实测值与"参照数据"的差距是否在容差之内。参照数据的来源，优先级从高到低：

  命令行 --report-baseline 或 versions.yaml 的 test_packages.report_baseline 指定了以前的测试数据
      每一项取其中各节点的最佳值（baseline），报告里的每台节点都与它比较
  都没有指定
      用工具里记录下来的参照数据（RECORDED_BASELINES）：A100 记录的是 2026-12-23 两次测试里各项的最佳值，
      所以只测一台节点也能出报告
  参照数据里没有的项（例如后来新增的测试项）
      以本次报告里的其它节点为参照，每一项取各节点中的最佳值；只有这一台节点有结果时不做差距判定

  达标   与参照数据的差距不超过这一项的容差
  告警   超过容差，没有超过告警上限
  不达标 超过告警上限

容差（与参照数据的差距，百分数），按数值本身的稳定程度定：
  cuBLAS 各精度            5%（告警上限 15%）   同一型号的显卡算力很稳定，差出 5% 就值得看
  GPU Burn、NCCL 带宽、
  STREAM、sysbench        10%（告警上限 20%）
  NCCL 小消息时延          20%（告警上限 50%）   8 字节消息的时延抖动大，差得非常多才算问题

单张显卡的算力同样与参照数据里最快的显卡比较（参照数据里没有这一项的单卡算力时，与本次各节点中最快的那张比较）。
不依赖理论值、本身就是对错的检查照常保留：GPU Burn 的每卡结论和温度、结果表是否完整、STREAM 各次运行
是否稳定、Scale 与 Copy 是否接近、sysbench 的多线程扩展效率。

参照数据和差距只用于判定，不写进报告：客户看到的是实测值和结论，未达标的项另外写明与参照数据无关的
原因（显卡报错、温度超限、测试过程不稳定等）。

参照数据与本次被测的必须是同一种显卡，所以客户口径目前只支持 A100；条件不满足时直接报错，
不悄悄退回内部口径。
"""

import copy
import re
from typing import Any, Dict, List, Optional, Tuple

from src.report import analyze
from src.utils import bench_parsers as bench

AUDIENCE_INTERNAL, AUDIENCE_CUSTOMER = "internal", "customer"
AUDIENCES = (AUDIENCE_INTERNAL, AUDIENCE_CUSTOMER)

CUSTOMER_GPU_KEYS = ("a100",)       # 规格表（theory.GPU_PROFILES）里支持客户口径的型号
CUSTOMER_GPU_NAMES = "A100"

# 各类数值的 (达标容差 %, 告警上限 %)
TOLERANCES = {"compute": (5.0, 15.0), "load": (10.0, 20.0), "latency": (20.0, 50.0)}
SYSBENCH_SCALING_MIN_PCT = 85.0     # 多线程扩展效率（%）低于它说明峰值没有随线程数增长

_GPUBURN_MODES = (("双精度档", "dp"), ("单精度档", "sp"), ("Tensor Core档", "tc"))
_THREADS_IN_ITEM = re.compile(r"（\d+ 线程）")     # sysbench 峰值行的名字带着线程数，各台节点的线程数可以不同
NO_REFERENCE_NOTE = "没有可比较的数据（本次只有这一台节点有这项结果，参照数据里也没有这一项），未做差距判定"

# 记录下来的参照数据：客户口径没有指定以前的测试数据时用它。{显卡型号: {测试: {项目: {"value": 最佳值, "card": 最快的单卡算力}}}}。
# a100 取自 2026-12-23 的两次测试：ai-modeltrain-prod-kworker-02-gpu（bundle_20261223_144010）、
# ai-modeltrain-prod-kworker-23-gpu（bundle_20261223_154006），每一项取两台中较好的值，单卡算力取最快的一张卡。
# 数值就是 baseline_of 对这两份数据的输出（最佳值保留 4 位小数，单卡算力保留 1 位），换一份记录时用它重新取值。
# STREAM 和 sysbench 的数值取决于 CPU、内存的型号，换成别的机型测试时要重新记录。
RECORDED_BASELINES = {
    "a100": {
        "nccl": {
            "all_reduce 最小时延（8 字节消息）": {"value": 48.47, "card": None},
            "all_reduce 总线带宽": {"value": 231.1, "card": None},
            "alltoall 最小时延（8 字节消息）": {"value": 1.36, "card": None},
            "alltoall 算法带宽": {"value": 247.28, "card": None},
            "alltoall 总线带宽": {"value": 216.37, "card": None},
        },
        "gpuburn": {
            "GPU Burn Tensor Core档（参数 -tc） 平均算力": {"value": 142.8831, "card": 146367.0},
        },
        "stream": {
            "STREAM Triad": {"value": 240.9423, "card": None},
            "STREAM Copy": {"value": 226.566, "card": None},
            "STREAM Scale": {"value": 213.7293, "card": None},
            "STREAM Add": {"value": 254.8309, "card": None},
        },
        "cublas": {
            "cuBLAS FP64（ddd）": {"value": 19.3975, "card": 19407.0},
            "cuBLAS FP32（sss）": {"value": 19.0076, "card": 19032.8},
            "cuBLAS TF32（sss_fast_tf32）": {"value": 141.3321, "card": 144415.5},
            "cuBLAS FP16（hhh）": {"value": 273.3372, "card": 279761.3},
            "cuBLAS FP16（FP32 累加）（hsh）": {"value": 278.7085, "card": 284248.3},
            "cuBLAS FP16 混合（hss）": {"value": 276.4163, "card": 282025.7},
            "cuBLAS BF16（tst）": {"value": 277.6635, "card": 283201.7},
        },
        "sysbench": {
            "sysbench 单线程": {"value": 3983.87, "card": None},
            "sysbench 峰值": {"value": 468548.96, "card": None},
        },
    },
}


def check(nodes: List[Tuple[str, Dict[str, Any]]], baseline: Optional[List[Tuple[str, Dict[str, Any]]]] = None) -> None:
    """客户口径能不能用于这批节点；不能时抛 ValueError，说明原因。baseline 是以前的测试数据的分析结果"""
    for members, label in ((nodes, "本次被测"), (baseline or [], "参照数据里")):
        unsupported = sorted({(node.get("hw") or {}).get("gpu_name") or "未识别的显卡"
                              for _, node in members
                              if (node.get("profile") or {}).get("key") not in CUSTOMER_GPU_KEYS})
        if unsupported:
            raise ValueError("客户口径目前只支持 %s，%s的显卡是: %s" % (CUSTOMER_GPU_NAMES, label, "、".join(unsupported)))
    if len(nodes) < 2 and not baseline and not _recorded(nodes):
        raise ValueError("客户口径以本次被测的节点互为参照，至少需要两台节点的结果（本次 %d 台），"
                         "工具里也没有为这种显卡记录参照数据；只有一台时，请用 --report-baseline 指定一份以前的测试数据"
                         % len(nodes))


def _recorded(nodes: List[Tuple[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Dict[str, Optional[float]]]]:
    """工具里记录的参照数据里，适用于这批节点的那一份（各台是同一种显卡，见 check）；没有记录时是空字典"""
    key = (nodes[0][1].get("profile") or {}).get("key") if nodes else None
    return RECORDED_BASELINES.get(key, {})


def baseline_of(nodes: List[Tuple[str, Dict[str, Any]]]) -> Dict[str, Dict[str, Dict[str, Optional[float]]]]:
    """从以前的测试数据里取出每一项的参照值：{测试: {匹配名: {"value": 各节点中的最佳值, "card": 最快显卡的算力}}}

    时延取最小值，其余取最大值。温度、多线程扩展效率这类不拿来做节点间比较的行不取。
    """
    reference: Dict[str, Dict[str, Dict[str, Optional[float]]]] = {}
    for _, node in nodes:
        for key in analyze.TEST_TITLES:
            result = node["tests"].get(key) or {}
            for row in result.get("rows", []):
                if not _comparable(row):
                    continue
                slot = reference.setdefault(key, {}).setdefault(_same_item(key, row["item"]), {"value": None, "card": None})
                better = min if row["unit"] == "us" else max
                slot["value"] = row["measured"] if slot["value"] is None else better(slot["value"], row["measured"])
                cards = [value for value in _per_gpu(key, result, row).values() if value] + [slot["card"]]
                if any(value is not None for value in cards):
                    slot["card"] = max(value for value in cards if value is not None)
    return reference


def apply(nodes: List[Tuple[str, Dict[str, Any]]],
          baseline: Optional[List[Tuple[str, Dict[str, Any]]]] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """按客户口径重新判定每一项。返回新的节点列表，传入的分析结果不被改动

nodes: [(主机名, analyze.analyze_node 的结果)]；baseline 是以前的测试数据的同一结构，有它时以它为参照。
各测试的行沿用 analyze 的结构，理论值相关的字段清空；baseline 和 gap（与参照数据的差距，百分数）只留在
数据里，报告不列。
"""
    check(nodes, baseline)
    reference = baseline_of(baseline) if baseline else _recorded(nodes)
    nodes = copy.deepcopy(nodes)
    for key in analyze.TEST_TITLES:
        found = [(hostname, node["tests"][key]) for hostname, node in nodes if (node["tests"].get(key) or {}).get("found")]
        for hostname, result in found:
            others = [(host, other) for host, other in found if host != hostname]
            rows = [_rebase(key, hostname, result, row, others, reference) for row in result["rows"]]
            result["rows"] = [row for row in rows if _listed(key, row)]
            result["verdict"] = analyze.worst([row["verdict"] for row in result["rows"]])
    for _, node in nodes:
        node["issues"] = analyze.collect_issues(node["tests"])
        left = [row["item"] for result in node["tests"].values() for row in result.get("rows", [])
                if row["verdict"] == bench.UNKNOWN]
        if left:      # 客户报告里不能出现"仅记录"：新增了测试项却没有定判法时，宁可不出报告
            raise ValueError("客户口径下这些项目还没有判定方法: %s" % "、".join(left))
    return nodes


def gap_pct(measured: float, baseline: float, lower_is_better: bool = False) -> float:
    """实测值落后参照值多少（百分数，不小于 0，保留一位小数）。lower_is_better 用于时延这类越小越好的数值"""
    if baseline <= 0:
        return 0.0
    behind = (measured - baseline) if lower_is_better else (baseline - measured)
    return round(behind / baseline * 100.0, 1) if behind > 0 else 0.0


def tolerance_lines() -> List[str]:
    """报告"口径说明"里的容差：每类数值一句。小消息时延不列在客户报告里，这里也不写"""
    def line(name: str, pair: Tuple[float, float]) -> str:
        return "%s：与参照数据的差距不超过 %g%% 为达标（告警上限 %g%%）" % ((name,) + pair)
    return [line("cuBLAS 各精度", TOLERANCES["compute"]),
            line("GPU Burn 平均算力、NCCL 带宽、STREAM、sysbench", TOLERANCES["load"])]


# ---------------------------------------------------------------------------
# 一行的判定
# ---------------------------------------------------------------------------
def _comparable(row: Dict[str, Any]) -> bool:
    """这一行的数值能不能拿来在节点之间比较（温度和扩展效率只按自身要求判定，结果不完整的行没有数值）"""
    return (row["verdict"] not in (analyze.NA, analyze.MISSING) and not row.get("text")
            and row.get("measured") is not None and row["unit"] not in ("℃", "%"))


def _listed(key: str, row: Dict[str, Any]) -> bool:
    """客户报告里列不列这一行（与客户报告的版式一致）：没有运行、不适用的不列；
    NCCL 只列总线带宽（小消息时延、alltoall 的算法带宽不单列）"""
    if row["verdict"] in (analyze.NA, analyze.MISSING):
        return False
    if key == "nccl":
        return row["item"].endswith("总线带宽")
    return True


def _same_item(key: str, item: str) -> str:
    """行的匹配名：去掉内部口径里"（只记录）"的后缀和 sysbench 峰值行里的线程数"""
    item = item.replace("（只记录）", "")
    return _THREADS_IN_ITEM.sub("", item) if key == "sysbench" else item


def _peer(key: str, row: Dict[str, Any], other: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """同一项在另一台节点上的那一行；那边没有这一项、或者这一项不适用时返回 None"""
    wanted = _same_item(key, row["item"])
    found = next((r for r in other.get("rows", []) if _same_item(key, r["item"]) == wanted), None)
    return None if found is None or found["verdict"] in (analyze.NA, analyze.MISSING) else found


def _rebase(key: str, hostname: str, result: Dict[str, Any], row: Dict[str, Any],
            others: List[Tuple[str, Dict[str, Any]]], reference: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """客户报告里的一行：去掉理论值相关的字段，结论换成与参照数据比较的结果"""
    public = dict(row, item=row["item"].replace("（只记录）", ""), theory=None, basis="", utilization=None,
                  requirement=None, baseline=None, gap=None, line="")
    if row["verdict"] in (analyze.NA, analyze.MISSING):
        public["note"] = row["note"].replace("，按规格表不测试", "")
        return public
    if row.get("text") or row["unit"] == "℃":
        return public                                   # GPU Burn 的每卡结论、温度：原本就是按对错判定
    if key == "sysbench" and row["unit"] == "%":
        return _judge_scaling(row, public)
    if row["measured"] is None:
        # 没有数值可比较。内部口径里这类行要么已经因为结果不完整判了不达标，要么只是没有数据
        kept = row["verdict"] if row["verdict"] in (bench.FAIL, bench.WARN) else analyze.MISSING
        return dict(public, verdict=kept)
    return _judge_value(key, hostname, result, row, public, others, reference)


def _judge_scaling(row: Dict[str, Any], public: Dict[str, Any]) -> Dict[str, Any]:
    """sysbench 的多线程扩展效率是 CPU 自身的性质，和别的节点比较没有意义，按经验值判定"""
    value = row["measured"]
    if value is None:
        return dict(public, verdict=analyze.MISSING, note="读不到物理核数或单线程结果，算不出多线程扩展效率")
    passed = value >= SYSBENCH_SCALING_MIN_PCT
    return dict(public, verdict=bench.PASS if passed else bench.WARN, note="" if passed else row["note"])


def _judge_value(key: str, hostname: str, result: Dict[str, Any], row: Dict[str, Any], public: Dict[str, Any],
                 others: List[Tuple[str, Dict[str, Any]]], reference: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """有数值可比较的一行。三步的结论取最差的：与参照数据的差距、显卡之间的差距、这一项自带的检查"""
    lower_is_better = row["unit"] == "us"                # 只有小消息时延是越小越好
    measured = row["measured"]
    kind = "latency" if lower_is_better else ("compute" if key == "cublas" else "load")
    pass_pct, warn_pct = TOLERANCES[kind]
    verdict, notes = bench.PASS, []

    # 1. 与参照数据的差距。参照数据（指定的以前的测试数据，或工具里记录的）里有这一项时以它为准，本次报告里的
    #    节点之间不再互相比较；它里面没有这一项时，以本次报告里其它节点的数值为参照
    slot = (reference or {}).get(key, {}).get(_same_item(key, row["item"])) or {}
    peers = []
    for host, other in others:
        peer = _peer(key, row, other)
        if peer and peer.get("measured") is not None:
            peers.append((host, other, peer))
    if slot.get("value") is not None:
        values = [measured, slot["value"]]
    else:
        values = [measured] + [peer["measured"] for _, _, peer in peers]
    if len(values) < 2:
        baseline, gap = None, None
        notes.append(NO_REFERENCE_NOTE)
    else:
        baseline = min(values) if lower_is_better else max(values)
        gap = gap_pct(measured, baseline, lower_is_better)
        verdict = bench.PASS if gap <= pass_pct else (bench.WARN if gap <= warn_pct else bench.FAIL)

    # 2. 显卡之间的差距（cuBLAS 各精度、GPU Burn 各档）：一台节点里只有一张卡偏慢时，节点平均值上看不出来。
    #    参照数据里有这一项的显卡算力时以其中最快的为准，否则在本次报告的各台节点之间找最快的
    own = _per_gpu(key, result, row)
    mine = {(hostname, gpu): value for gpu, value in own.items() if value}
    elsewhere = [value for _, other, peer in peers for value in _per_gpu(key, other, peer).values() if value]
    if slot.get("card"):
        fastest = slot["card"]
    else:
        fastest = max(list(mine.values()) + elsewhere) if len(mine) + len(elsewhere) >= 2 else None
    slow = {card: value for card, value in mine.items() if fastest and gap_pct(value, fastest) > pass_pct}
    if slow:
        worst = max(gap_pct(value, fastest) for value in slow.values())
        verdict = bench.FAIL if worst > warn_pct else analyze.worst([verdict, bench.WARN])
        notes.insert(0, "偏慢的显卡: %s" % "、".join(
            "%s GPU %d（低 %.1f%%）" % (host, gpu, gap_pct(value, fastest)) for (host, gpu), value in sorted(slow.items())))
    tested = len(mine)
    if key == "cublas" and result.get("gpu_count") and tested < result["gpu_count"]:
        notes.append("%d 张卡里只有 %d 张有结果" % (result["gpu_count"], tested))
        verdict = analyze.worst([verdict, bench.WARN])

    # 3. 这一项自带的、与理论值无关的检查
    for text, level in _own_notes(key, result, row):
        if text:
            notes.append(text)
            if level == bench.WARN:
                verdict = analyze.worst([verdict, bench.WARN])

    return dict(public, verdict=verdict, note=analyze.join(*notes), baseline=baseline, gap=gap)


def _per_gpu(key: str, result: Dict[str, Any], row: Dict[str, Any]) -> Dict[Any, Any]:
    """一台节点在这一项上每张显卡的数值（可能含 None）"""
    if key == "cublas":
        return (row.get("extra") or {}).get("per_gpu") or {}
    mode = next((mode for label, mode in _GPUBURN_MODES if label in row["item"]), None)
    return (result.get("per_gpu") or {}).get(mode) or {}


def _own_notes(key: str, result: Dict[str, Any], row: Dict[str, Any]) -> List[Tuple[str, str]]:
    """这一项自带的、与参照数据无关的检查：(文字, 严重程度)，没有可说的返回空文字"""
    if key != "stream":
        return []
    # 报告是给客户看的：只说结论和建议，不罗列各次运行的耗时（内部口径的说明见 analyze._stream_stability_note 等）
    if row["item"] == "STREAM Triad":
        problem = "这次测试中各次运行的耗时相差较大，测试期间机器上可能有其它负载，建议在机器空闲时复测"
        return [(problem if result.get("stability_note") else "", bench.WARN)]
    if row["item"].startswith("STREAM Scale"):
        problem = "Scale 与 Copy 的带宽本应接近，这次 Scale 明显偏低，建议复测"
        return [(problem if result.get("scale_note") else "", bench.WARN)]
    return []
