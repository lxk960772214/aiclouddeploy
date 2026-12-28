"""
性能测试报告的排版：把分析结果写成 Markdown 和一份自包含的 HTML

目标机器通常不能联网，所以两种格式都只依赖 Python 标准库：Markdown 是主要产物；
HTML 把样式写在文件内部，不引用任何外部资源，用浏览器打开即可阅读或打印成 PDF。
表头和结论用词沿用 aicloud-platform 的报告模板（验收项 / 验收线 / 实测 / 结论）。

报告有两种口径，由 audience 选择。内部口径（默认）对照理论值和验收线；客户口径（customer）每项只列实测值和
结论，结论由实测值与参照数据的差距得出（参照数据默认是工具里记录的，也可以用 --baseline 指定以前的测试数据），规则见 customer.py。

命令行（离线，不连机器）：
    python src/report/render.py <采集目录或 tar.gz> [-o 输出目录] [--audience internal|customer] [--baseline 以前的测试数据]
"""

import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))   # 直接运行本文件时能找到 src 包

from src.report import analyze, collect, customer   # noqa: E402
from src.utils import bench_parsers as bench   # noqa: E402

COMPARE_HEADERS = ["测试项", "实测值", "理论值", "实测/理论", "验收线", "结论", "说明"]
# 客户口径：每项只列实测值和结论。结论由实测值与参照数据的差距得出，参照数据和差距不列（见 customer.py）
CUSTOMER_HEADERS = ["测试项", "实测值", "结论"]
CUSTOMER_KEY_HEADERS = ["节点", "测试项目", "关键实测值", "结论"]
# 数值的小数位，按单位分
_DIGITS = {"GB/s": 2, "TFLOPS": 1, "℃": 0, "us": 2, "events/s": 0, "%": 1}
NOTE_LINES = [
    "**实测值**：各测试步骤在节点上写出的结果文件里的数值，一个节点一个结果，不做跨节点平均。",
    "**理论值**：厂商公布的规格（算力为稠密非稀疏值，NVLink 带宽为双向合计值折算成的单向带宽）。",
    "**实测/理论**：实测值占理论值的比例，只作参考，直接反映离硬件上限还有多远。",
    "**验收线**：项目验收要求；没有验收线的项目写明判定依据或「只记录」。",
    "**结论**：达标 / 告警 / 不达标 按验收线和利用率阈值判定；仅记录 = 有数据但没有基准；"
    "未采集 = 这次没有运行或结果文件缺失；不适用 = 这型硬件不支持。",
]
CUSTOMER_NOTE_LINES = [
    "**实测值**：各测试步骤在节点上写出的结果文件里的数值，一个节点一个结果，不做跨节点平均。",
    "**结论**：达标 / 告警 / 不达标 由实测值与参照数据的差距判定：差距在容差之内为达标，超过容差为告警，"
    "超过告警上限为不达标。参照数据取自同一型号节点的测试结果，不在报告中列出；"
    "未采集 = 这次没有运行或结果文件缺失；不适用 = 这型硬件不支持。",
]


# ---------------------------------------------------------------------------
# 同时产出 Markdown 和 HTML 的文档
# ---------------------------------------------------------------------------
class Document:
    def __init__(self, title: str):
        self.title = title
        self._md: List[str] = ["# %s" % title, ""]
        self._html: List[str] = ["<h1>%s</h1>" % _inline(title)]

    def heading(self, level: int, text: str) -> None:
        self._md += ["%s %s" % ("#" * level, text), ""]
        self._html.append("<h%d>%s</h%d>" % (level, _inline(text), level))

    def paragraph(self, text: str) -> None:
        self._md += [text, ""]
        self._html.append("<p>%s</p>" % _inline(text))

    def quote(self, lines: List[str]) -> None:
        self._md += ["> " + line for line in lines] + [""]
        self._html.append("<blockquote>%s</blockquote>" % "".join("<p>%s</p>" % _inline(line) for line in lines))

    def bullets(self, items: List[str]) -> None:
        self._md += ["- " + item for item in items] + [""]
        self._html.append("<ul>%s</ul>" % "".join("<li>%s</li>" % _inline(item) for item in items))

    def table(self, headers: List[str], rows: List[List[Any]], verdict_col: Optional[int] = None) -> None:
        """rows 的单元格是字符串，或 ("bar", 百分数)、("badge", 结论文字) 两种标记"""
        if not rows:
            self.paragraph("（没有数据）")
            return
        md_rows, html_rows = [], []
        for row in rows:
            md_cells, html_cells = [], []
            for index, cell in enumerate(row):
                text = _md_cell(cell)
                md_cells.append(text)
                html_cells.append(_html_cell(cell, badge=(verdict_col is not None and index == verdict_col)))
            md_rows.append(md_cells)
            html_rows.append(html_cells)
        self._md.append("| " + " | ".join(headers) + " |")
        self._md.append("|" + "|".join("---" if index == 0 else "---:" for index in range(len(headers))) + "|")
        self._md += ["| " + " | ".join(row) + " |" for row in md_rows]
        self._md.append("")
        head = "".join("<th%s>%s</th>" % (' class="num"' if index else "", _inline(name)) for index, name in enumerate(headers))
        body = "".join("<tr>%s</tr>" % "".join("<td%s>%s</td>" % (' class="num"' if index else "", cell) for index, cell in enumerate(row))
                       for row in html_rows)
        self._html.append("<table><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (head, body))

    def markdown(self) -> str:
        return "\n".join(self._md).strip() + "\n"

    def html(self) -> str:
        return ("<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n"
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
                "<title>%s</title>\n<style>%s</style>\n</head>\n<body>\n%s\n</body>\n</html>\n"
                % (_escape(self.title), _CSS, "\n".join(self._html)))


def _escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _inline(text: str) -> str:
    """转义后保留粗体标记"""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", _escape(text))


def _md_cell(cell: Any) -> str:
    if isinstance(cell, tuple) and cell[0] == "bar":
        return "%.1f%%" % cell[1]
    if isinstance(cell, tuple) and cell[0] == "badge":
        # 不达标在 Markdown 里保持加粗，其余结论用括号标注
        return "**%s**" % cell[1] if cell[1] == analyze.VERDICT_LABELS[bench.FAIL] else cell[1]
    return str(cell).replace("|", "\\|").replace("\n", " ")


def _html_cell(cell: Any, badge: bool = False) -> str:
    if isinstance(cell, tuple) and cell[0] == "bar":
        width = max(0, min(100, cell[1]))
        return ('<span class="bar"><i style="width:%.1f%%"></i></span> %.1f%%' % (width, cell[1]))
    if isinstance(cell, tuple) and cell[0] == "badge":
        return '<span class="badge %s">%s</span>' % (_BADGE_CLASS.get(cell[1], "none"), _escape(cell[1]))
    return _inline(cell) if not badge else '<span class="badge none">%s</span>' % _escape(cell)


_BADGE_CLASS = {"达标": "pass", "告警": "warn", "不达标": "fail", "仅记录": "info", "未采集": "missing", "不适用": "na"}

_CSS = """
body{font-family:"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC","Helvetica Neue",Arial,sans-serif;
     font-size:14px;line-height:1.6;color:#1a1a1a;max-width:1180px;margin:0 auto;padding:24px 32px}
h1{font-size:26px;font-weight:800;border-bottom:3px solid #eee;padding-bottom:8px}
h2{font-size:20px;border-bottom:1px solid #ddd;padding-bottom:6px;margin-top:36px}
h3{font-size:16px;margin-top:24px}
table{border-collapse:collapse;width:100%;margin:10px 0 18px;font-size:13px}
th,td{border:1px solid #ddd;padding:6px 10px;text-align:right;vertical-align:top}
th:first-child,td:first-child{text-align:left}
th{background:#f2f2f2;font-weight:600}
tr:nth-child(even) td{background:#fafafa}
blockquote{margin:12px 0;padding:8px 16px;border-left:4px solid #ddd;background:#fafafa;color:#333}
blockquote p{margin:2px 0}
.bar{display:inline-block;width:72px;height:9px;background:#eee;border-radius:5px;overflow:hidden;vertical-align:middle;margin-right:6px}
.bar i{display:block;height:100%;background:#4c8bf5}
.badge{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
.badge.pass{background:#e6f4ea;color:#1a7f37}.badge.warn{background:#fff8c5;color:#9a6700}
.badge.fail{background:#ffebe9;color:#cf222e;font-weight:700}.badge.info{background:#eef1f4;color:#57606a}
.badge.missing{background:#fff;color:#8c959f;border:1px solid #d0d7de}.badge.na{background:#f6f8fa;color:#8c959f}
.note{color:#57606a;font-size:13px}
@media print{body{padding:0;max-width:none}h2{page-break-after:avoid}table{page-break-inside:auto}tr{page-break-inside:avoid}}
"""


# ---------------------------------------------------------------------------
# 数值格式
# ---------------------------------------------------------------------------
def _fmt(value: Optional[float], unit: str = "", digits: Optional[int] = None) -> str:
    if value is None:
        return "未采集" if unit else "—"
    return "%s %s" % (format(value, ",.%df" % (digits if digits is not None else _DIGITS.get(unit, 2))), unit)


def _size(size: int) -> str:
    for unit, scale in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if size >= scale:
            return "%g %s" % (size * 1.0 / scale, unit) if size % scale == 0 else "%.2f %s" % (size * 1.0 / scale, unit)
    return "%d B" % size


def _badge(verdict: str):
    return ("badge", analyze.VERDICT_LABELS.get(verdict, verdict))


# ---------------------------------------------------------------------------
# 各测试的表格
# ---------------------------------------------------------------------------
def _compare_table(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    rows = []
    for row in result.get("rows", []):
        unit = row["unit"]
        measured = row["text"] if row.get("text") else _fmt(row["measured"], unit)
        if customer_mode:
            rows.append([row["item"], measured, _badge(row["verdict"])])
        else:
            theory = _fmt(row["theory"], unit, digits=1) if row["theory"] is not None else "—"
            util = ("bar", row["utilization"]) if row["utilization"] is not None else "—"
            rows.append([row["item"], measured, theory, util, row["line"] or "—", _badge(row["verdict"]),
                         row["note"] or ""])
    if customer_mode:
        doc.table(CUSTOMER_HEADERS, rows, verdict_col=2)
    else:
        doc.table(COMPARE_HEADERS, rows, verdict_col=5)


def _nccl_section(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    _compare_table(doc, result, customer_mode)
    for name, samples in sorted((result.get("sweeps") or {}).items()):
        if not samples:
            continue
        # 消息大小从 8 字节倍增到上限，行数多时只列最大的几档
        shown = samples[-7:]
        rows = []
        for sample in shown:
            out = sample.get("out-of-place") or {}
            cells = [_size(sample["size"]), _fmt(out.get("time"), "us")]
            if not customer_mode:                       # 客户口径的版式里只列总线带宽
                cells.append(_fmt(out.get("algbw"), "GB/s"))
            rows.append(cells + [_fmt(out.get("busbw"), "GB/s")])
        title = name.replace("_default", "").replace("_perf", "")
        doc.paragraph("%s：最大几档消息规格的总线带宽" % title)
        doc.table(["消息大小", "用时", "总线带宽"] if customer_mode else ["消息大小", "用时", "算法带宽", "总线带宽"], rows)


def _gpuburn_section(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    _compare_table(doc, result, customer_mode)
    per_gpu = result.get("per_gpu") or {}
    modes = [mode for mode in ("dp", "sp", "tc") if per_gpu.get(mode)]
    if not modes:
        return
    gpus = sorted({gpu for mode in modes for gpu in per_gpu[mode]})
    rows = []
    for mode in modes:
        values = [per_gpu[mode].get(gpu) for gpu in gpus]
        got = [v for v in values if v]
        rows.append([analyze.GPUBURN_MODE_LABELS[mode] + "（%s）" % analyze.GPUBURN_FLAGS[mode]]
                     + ["%.1f" % (v / 1000.0) if v else "—" for v in values]
                     + ["%.1f" % (sum(got) / len(got) / 1000.0) if got else "—",
                        "%.1f~%.1f" % (min(got) / 1000.0, max(got) / 1000.0) if got else "—"])
    doc.paragraph("每张卡的算力（TFLOPS）")
    doc.table(["档位"] + ["GPU %d" % gpu for gpu in gpus] + ["平均", "最低~最高"], rows)


def _stream_section(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    if not customer_mode:      # 客户口径的报告里没有理论带宽
        doc.paragraph("内存理论带宽的来源：%s。" % (result.get("memory") or {}).get("source", "未知"))
    _compare_table(doc, result, customer_mode)
    if any(name in row["item"] for row in result.get("rows", []) for name in ("Copy", "Scale", "Add")):
        doc.paragraph("Copy、Scale 每个元素读 1 个、写 1 个，Add、Triad 读 2 个、写 1 个。"
                      "多数机器上 Copy、Scale 的带宽比 Triad 低 10%~20%，属于正常现象；"
                      "Scale 与 Copy 读写的字节数相同，两者的带宽应当接近。")


def _cublas_section(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    _compare_table(doc, result, customer_mode)
    rows = []
    for row in result.get("rows", []):
        per_gpu = (row.get("extra") or {}).get("per_gpu") or {}
        if not per_gpu:
            continue
        gpus = sorted(per_gpu)
        values = [per_gpu[gpu] for gpu in gpus]
        rows.append([row["item"]] + ["%.1f" % (v / 1000.0) for v in values]
                     + ["%.1f" % (sum(values) / len(values) / 1000.0),
                        "%.1f~%.1f" % (min(values) / 1000.0, max(values) / 1000.0)])
    if rows:
        doc.paragraph("每张卡的算力（TFLOPS）")
        head = max((len(r) for r in rows))
        doc.table(["精度"] + ["GPU %d" % gpu for gpu in range(head - 3)] + ["平均", "最低~最高"], rows)


def _sysbench_section(doc: Document, result: Dict[str, Any], customer_mode: bool = False) -> None:
    _compare_table(doc, result, customer_mode)
    tiers = result.get("tiers") or []
    if tiers:
        single = dict(tiers).get(1)
        rows = [[str(threads), _fmt(rate, "events/s"), "%.2f" % (rate / single) if single else ""]
                for threads, rate in tiers]
        doc.paragraph("各线程档位")
        doc.table(["线程数", "events/s", "相对单线程倍数"], rows)


_SECTIONS = (("nccl", "NCCL 单机多卡通信（all_reduce / alltoall 等）", _nccl_section),
             ("gpuburn", "GPU Burn 烤机", _gpuburn_section),
             ("stream", "STREAM 内存带宽", _stream_section),
             ("cublas", "cuBLAS 矩阵乘算力", _cublas_section),
             ("sysbench", "sysbench CPU 整数性能", _sysbench_section))


# ---------------------------------------------------------------------------
# 整份报告
# ---------------------------------------------------------------------------
def render(nodes: List[Tuple[str, Dict[str, Any]]], meta: Optional[Dict[str, Any]] = None,
           audience: str = customer.AUDIENCE_INTERNAL) -> Tuple[str, str]:
    """nodes: [(主机名, analyze.analyze_node 的结果)]，客户口径时须先经过 customer.apply；返回 (Markdown, HTML)"""
    meta = meta or {}
    customer_mode = audience == customer.AUDIENCE_CUSTOMER
    gpu_names = sorted({(node.get("hw") or {}).get("gpu_name") or "GPU" for _, node in nodes})
    gpu_title = gpu_names[0] if len(gpu_names) == 1 else "GPU"
    gpu_title = re.sub(r"^NVIDIA\s+", "", gpu_title)
    doc = Document("%s 节点性能测试报告" % gpu_title)
    generated = time.strftime("%Y-%m-%d %H:%M:%S")
    doc.quote([join_lines("集群：%s" % (meta.get("cluster") or "（未填写）"),
                         "采集时间：%s" % (meta.get("collected_at") or "（手工拷贝的结果文件）"),
                         "生成时间：%s" % generated, "节点数：%d" % len(nodes)),
               "测试项目：单机 NCCL、GPU Burn、STREAM 内存带宽、cuBLAS 矩阵乘、sysbench CPU。"])

    # 结论总表：每个节点一行，每个测试一列
    rows = []
    for hostname, node in nodes:
        cells = [hostname]
        for key, title, _ in _SECTIONS:
            result = node["tests"].get(key) or {}
            cells.append(_badge(result.get("verdict", analyze.MISSING)))
        rows.append(cells)
    doc.heading(2, "1. 结论总表")
    doc.table(["节点"] + [title.split("（")[0].strip() for _, title, _ in _SECTIONS], rows)

    # 关键指标：每个节点每个测试最重要的一个数
    key_rows = []
    for hostname, node in nodes:
        for key, title, _ in _SECTIONS:
            result = node["tests"].get(key) or {}
            key_rows.append([hostname, title.split("（")[0].strip()] + _key_cells(result, customer_mode))
    doc.heading(2, "2. 关键指标")
    doc.table(CUSTOMER_KEY_HEADERS if customer_mode else
              ["节点", "测试项目", "关键实测值", "理论值", "实测/理论", "验收线", "结论"], key_rows,
              verdict_col=3 if customer_mode else 6)

    index = 3
    for hostname, node in nodes:
        doc.heading(2, "%d. %s" % (index, hostname))
        doc.heading(3, "%d.1 机器配置" % index)
        doc.table(["部件", "规格"], [[part, spec] for part, spec in node.get("hardware") or []])
        others = node.get("other_host_files") or []
        if others:
            hosts = sorted({analyze.hostname_of(name) or "" for name in others})
            doc.paragraph("结果目录里另有 %d 个文件名带其它主机名（%s）的结果文件，不属于这台节点这次的结果，没有采用。"
                          % (len(others), "、".join(hosts)))
        for number, (key, title, drawer) in enumerate(_SECTIONS, start=2):
            doc.heading(3, "%d.%d %s" % (index, number, title))
            result = node["tests"].get(key) or {}
            if not result.get("found"):
                doc.paragraph("本次没有这项测试的结果（没有运行，或者结果文件没有采集到）。")
                continue
            drawer(doc, result, customer_mode)
        index += 1

    doc.heading(2, "%d. 问题与建议" % index)
    issues = ["%s：%s" % (hostname, issue) for hostname, node in nodes for issue in node.get("issues") or []]
    if issues:
        doc.bullets(issues)
    else:
        doc.paragraph("所有已测试的项目均达标，没有需要关注的问题。")
    doc.heading(2, "%d. 口径说明" % (index + 1))
    if customer_mode:
        doc.bullets(CUSTOMER_NOTE_LINES)
        doc.bullets(customer.tolerance_lines())
        doc.bullets(["单张显卡的算力同样按上述容差比较：有参照数据时与其中最快的显卡比，否则与本次各节点中最快的显卡比。",
                     "GPU Burn 的每卡结论和温度、STREAM 各次运行的稳定性、Scale 与 Copy 是否接近、"
                     "sysbench 的多线程扩展效率（不低于 %.0f%%）按测试本身的要求判定。" % customer.SYSBENCH_SCALING_MIN_PCT])
    else:
        doc.bullets(NOTE_LINES)
        doc.bullets(["数值来源：理论值和验收线取自 aicloud-platform 的 GPU 规格表（skills/tests/profiles/gpu_profiles.yaml），"
                     "判定阈值沿用它各个测试的解析脚本。",
                     "内存理论带宽按「通道数 × 速率 × 64 bit」计算；读不到内存条信息时按 CPU 型号的平台规格估算，"
                     "表中会注明是估算。"])
    return doc.markdown(), doc.html()


def join_lines(*parts: str) -> str:
    return " ｜ ".join(part for part in parts if part)


def _key_cells(result: Dict[str, Any], customer_mode: bool = False) -> List[Any]:
    """一个测试最重要的那一行（有验收线的优先，其次是带理论值的；客户口径按 key 标记取）"""
    rows = [row for row in result.get("rows", []) if row["measured"] is not None]
    missing = _badge(result.get("verdict", analyze.MISSING))
    if not rows:
        return ["未采集", missing] if customer_mode else ["未采集", "—", "—", "—", missing]
    row = (next((r for r in rows if r.get("key")), None) or next((r for r in rows if r.get("requirement")), None)
           or next((r for r in rows if r.get("theory")), None) or rows[0])
    unit = row["unit"]
    if customer_mode:
        return [_fmt(row["measured"], unit), _badge(row["verdict"])]
    return ([_fmt(row["measured"], unit), _fmt(row["theory"], unit, digits=1) if row["theory"] is not None else "—",
             ("bar", row["utilization"]) if row["utilization"] is not None else "—", row["line"] or "—",
             _badge(row["verdict"])])


# ---------------------------------------------------------------------------
# 输入：采集目录、tar.gz，或一个只有结果文件的目录
# ---------------------------------------------------------------------------
def load_nodes(source: str, work_dir: str = "/tmp") -> Tuple[List[Tuple[str, Dict[str, str], Dict[str, str]]], Dict[str, Any]]:
    """返回 ([(主机名, 硬件原始输出, 结果文件)], meta)

    输入可以是采集目录、它打成的 tar.gz，或者一个只放了结果文件的目录（手工拷贝的情况）。
    """
    if os.path.isdir(source) and not os.path.exists(os.path.join(source, "meta.json")):
        return _loose_nodes(source)
    bundle_dir, meta = collect.open_bundle(source, work_dir)
    if not meta.get("nodes"):
        return _loose_nodes(bundle_dir)
    nodes = []
    for info in meta["nodes"]:
        nodes.append((info["hostname"],) + analyze.load_node(os.path.join(bundle_dir, info["hostname"])))
    return nodes, meta


def _loose_nodes(source: str) -> Tuple[List[Tuple[str, Dict[str, str], Dict[str, str]]], Dict[str, Any]]:
    """手工拷来的目录：里面只有结果文件（可带一个 hardware/ 子目录），按一个节点处理"""
    raw, logs = {}, {}
    for name in os.listdir(source):
        path = os.path.join(source, name)
        if os.path.isfile(path) and name.endswith(".log"):
            with open(path, encoding="utf-8", errors="replace") as handle:
                logs[name] = handle.read()
    if not logs:
        raise ValueError(f"{source} 里没有测试结果文件（*.log）")
    hardware_dir = os.path.join(source, "hardware")
    if os.path.isdir(hardware_dir):
        for name in os.listdir(hardware_dir):
            with open(os.path.join(hardware_dir, name), encoding="utf-8", errors="replace") as handle:
                raw[name[:-4]] = handle.read()
    # 主机名是结果文件名共有的结尾：只看文件名里带主机名的文件（见 analyze.hostname_of），
    # 取出现最多的一个；不带主机名的文件（显卡配对测试、多机测试，以及 2026-12-24 之前 cuBLAS 的每卡原始文件）不参与
    hosts = [found for found in (analyze.hostname_of(name) for name in logs) if found]
    hostname = max(set(hosts), key=hosts.count) if hosts else ""
    return [(hostname, raw, logs)], {"cluster": os.path.basename(os.path.abspath(source)), "nodes": []}


def load_baseline(sources: Optional[Sequence[str]], work_dir: str = "/tmp") -> List[Tuple[str, Dict[str, Any]]]:
    """读入以前的测试数据（采集目录或它打成的 tar.gz），返回 [(主机名, 分析结果)]，用作客户口径的参照。

    可以给多份，例如两台节点各自的采集包：合在一起，每一项取其中的最佳值。
    每一份解到各自的目录里，和当前报告的数据、其它份互不覆盖。
    """
    nodes: List[Tuple[str, Dict[str, Any]]] = []
    for index, source in enumerate([sources] if isinstance(sources, str) else (sources or [])):
        loaded, _ = load_nodes(source, os.path.join(work_dir, "baseline-%d" % index))
        nodes += [(hostname, analyze.analyze_node(raw, logs, None, hostname)) for hostname, raw, logs in loaded]
    return nodes


def build(source: str, work_dir: str = "/tmp", config: Optional[Dict[str, Any]] = None,
          audience: str = customer.AUDIENCE_INTERNAL,
          baseline: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """从采集数据算出整份报告：{"markdown", "html", "nodes": [(主机名, 分析结果)], "meta"}

    客户口径时各节点先按 customer.apply 重新判定，baseline（以前的一份或几份测试数据）是它的参照；
    这批节点不适用客户口径时抛 ValueError。
    """
    loaded, meta = load_nodes(source, work_dir)
    nodes = [(hostname, analyze.analyze_node(raw, logs, config, hostname)) for hostname, raw, logs in loaded]
    if audience == customer.AUDIENCE_CUSTOMER:
        nodes = customer.apply(nodes, load_baseline(baseline, work_dir) if baseline else None)
    markdown, html = render(nodes, meta, audience)
    return {"markdown": markdown, "html": html, "nodes": nodes, "meta": meta}


def save(markdown: str, html: str, out_dir: str = "report", stamp: Optional[str] = None) -> Dict[str, str]:
    """把报告写进 out_dir；返回 Markdown / HTML 的路径"""
    base = os.path.join(out_dir, "performance_report_%s" % (stamp or time.strftime("%Y%m%d_%H%M%S")))
    os.makedirs(out_dir, exist_ok=True)
    paths = {"markdown": base + ".md", "html": base + ".html"}
    for kind, text in (("markdown", markdown), ("html", html)):
        with open(paths[kind], "w", encoding="utf-8") as handle:
            handle.write(text)
    return paths


def write_report(source: str, out_dir: str = "report", work_dir: str = "/tmp",
                 config: Optional[Dict[str, Any]] = None, audience: str = customer.AUDIENCE_INTERNAL,
                 baseline: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """从采集数据生成报告并写入 out_dir；返回生成的 Markdown / HTML 路径"""
    report = build(source, work_dir, config, audience, baseline)
    return save(report["markdown"], report["html"], out_dir)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="根据采集到的测试结果和硬件信息生成性能测试报告（离线，不连机器）")
    parser.add_argument("source", help="采集目录、采集目录打成的 tar.gz，或一个只放了结果文件的目录")
    parser.add_argument("-o", "--out", default="report", help="输出目录（默认 report/）")
    parser.add_argument("--audience", choices=customer.AUDIENCES, default=customer.AUDIENCE_INTERNAL,
                        help="报告口径：internal 对照理论值和验收线（默认）；customer 给客户看，只列实测值和结论，"
                             "结论由实测值与参照数据的差距得出（参照数据默认是工具里记录的 A100 测试结果，"
                             "也可以用 --baseline 指定以前的测试数据；"
                             "目前只支持 A100）")
    parser.add_argument("--baseline", action="append",
                        help="以前的测试数据（采集目录或 bundle_*.tar.gz），客户口径以它为参照：每一项取其中各节点的最佳值。"
                             "可重复指定，例如两台节点各自的采集包。不指定时用工具里记录的 A100 参照数据")
    args = parser.parse_args(argv)
    try:
        paths = write_report(args.source, args.out, audience=args.audience, baseline=args.baseline)
    except (ValueError, OSError) as error:
        print("生成失败：%s" % error)
        return 1
    for kind, path in paths.items():
        print("%s: %s" % (kind, os.path.abspath(path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
