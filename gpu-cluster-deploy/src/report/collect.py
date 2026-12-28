"""
采集生成性能测试报告所需的原始数据：节点的硬件信息 + 各测试的结果文件

采集与排版分开。采集结果是磁盘上的一个普通目录（每台节点一个子目录），它有三个用途：
直接排版、打包带到别的机器上排版、留档。排版不需要连机器，见 render.py。

    <目录>/
      meta.json                     集群名、采集时间、目录配置
      <节点名>/hardware/<名字>.txt   每条只读命令的原始输出（命令见 hardware.HARDWARE_COMMANDS）
      <节点名>/result/<文件名>.log   各测试步骤写到 result_dir / log_dir 的结果文件
"""

import hashlib
import json
import os
import shutil
import tarfile
import time
from typing import Any, Dict, List, Optional, Tuple

from src.report import analyze, hardware

# 各测试步骤写出的结果文件（在节点的 result_dir 和 log_dir 里）
RESULT_FILE_GLOBS = ["cublas_*.log", "gpuburn_*.log", "stream_*.log", "sysbench_*.log", "*_perf*.log"]
# 单个文件的上限：日志异常大（程序刷屏写错了）时不把控制机的磁盘写满
MAX_FILE_BYTES = 200 * 1024 * 1024


def _test_dirs(step) -> Tuple[Optional[str], Optional[str]]:
    config = getattr(getattr(step, "versions", None), "test_packages", None)
    return getattr(config, "result_dir", None), getattr(config, "log_dir", None)


def list_result_files(step, host: str) -> List[Tuple[str, int]]:
    """节点上属于测试结果的文件：[(路径, 字节数)]"""
    dirs = [d for d in _test_dirs(step) if d]
    if not dirs:
        return []
    names = " -o ".join("-name '%s'" % pattern for pattern in RESULT_FILE_GLOBS)
    command = ("find %s -maxdepth 1 -type f \\( %s \\) -size -%dc -printf '%%p\\t%%s\\n' 2>/dev/null | sort"
               % (" ".join(dirs), names, MAX_FILE_BYTES))
    result = step.execute_on_host(host, command, log_output=False)
    step._assert_connected(host, result)
    files = []
    for line in result.get("stdout", "").splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].isdigit() and os.path.basename(parts[0]).endswith(".log"):
            files.append((parts[0], int(parts[1])))
    return files


def collect_node(step, host: str, out_dir: str) -> Dict[str, Any]:
    """采集一台节点；返回这台节点的元信息"""
    shown = step.execute_on_host(host, "hostname")
    step._assert_connected(host, shown)
    hostname = shown.get("stdout", "").strip() or host
    node_dir = os.path.join(out_dir, hostname)
    os.makedirs(os.path.join(node_dir, "hardware"), exist_ok=True)
    os.makedirs(os.path.join(node_dir, "result"), exist_ok=True)

    hardware_files = []
    for name, command in hardware.HARDWARE_COMMANDS:
        result = step.execute_on_host(host, command, log_output=False, timeout=120)
        step._assert_connected(host, result)
        text = result.get("stdout", "")
        if result.get("stderr"):
            # 命令不存在、没有权限等原因写在 stderr 里，一起保存，便于事后判断为什么缺这一项
            text += "\n[stderr]\n" + result["stderr"].strip() + "\n"
        if result.get("exit_code") not in (None, 0):
            # 手工采集脚本用的是同一种记号；分析时见到它就把这一项当作没有采集到
            text += f"{hardware.EXIT_CODE_MARK} {result['exit_code']}\n"
        _write(os.path.join(node_dir, "hardware", name + ".txt"), text)
        hardware_files.append(name)

    result_files, incomplete, others = [], [], []
    for path, size in list_result_files(step, host):
        name = os.path.basename(path)
        owner = analyze.hostname_of(name)
        if owner and owner != hostname:
            # 结果目录是共用的：别的节点、或这台节点改主机名之前留下的旧文件，不是这次的结果，不采集
            others.append(name)
            continue
        text = step._read_remote_file(host, path)
        # 读回来的内容不可能比原文件小很多；明显偏短说明读取中途断了
        if len(text.encode("utf-8")) < size * 0.5:
            incomplete.append(f"{name}（{size} 字节，只读到 {len(text.encode('utf-8'))}）")
        _write(os.path.join(node_dir, "result", name), text)
        result_files.append({"name": name, "bytes": size})
    others.sort()

    info = {"host": host, "hostname": hostname, "hardware_files": hardware_files,
            "result_files": result_files, "incomplete": incomplete, "other_host_files": others}
    if incomplete:
        step.logger.warning(f"[{host}] 以下结果文件没有完整读回: " + "; ".join(incomplete))
    step.logger.info(f"[{host}] 已采集 {len(hardware_files)} 项硬件信息、{len(result_files)} 个结果文件")
    if others:
        step.logger.info(f"[{host}] 结果目录里还有 {len(others)} 个文件名带其它主机名的结果文件"
                         f"（{', '.join(sorted({analyze.hostname_of(name) or '' for name in others}))}），没有采集")
    return info


def collect(step, hosts: List[str], out_dir: str) -> Dict[str, Any]:
    """采集所有节点，写入 out_dir，并保存 meta.json"""
    os.makedirs(out_dir, exist_ok=True)
    infos, failed = [], []
    # _run_on_hosts_parallel 调用 func(host, *args)，这里把 step 绑进去
    results = step._run_on_hosts_parallel(hosts, lambda host, folder: collect_node(step, host, folder), out_dir)
    for host, info in results.items():
        if "error" in info:       # 采集过程抛了异常（_run_on_hosts_parallel 记录下来的）
            step.logger.error(f"[{host}] 采集失败，报告里不会有这台节点: {info['error']}")
            failed.append(host)
        else:
            infos.append(info)

    result_dir, log_dir = _test_dirs(step)
    meta = {"cluster": getattr(getattr(step, "config", None), "name", None),
            "collected_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "result_dir": result_dir, "log_dir": log_dir, "nodes": infos, "failed_hosts": failed}
    _write(os.path.join(out_dir, "meta.json"), json.dumps(meta, ensure_ascii=False, indent=2))
    return meta


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def write_bundle(bundle_dir: str, archive_path: str) -> str:
    """把采集目录打成 tar.gz，旁边生成 md5（拷贝后可以确认是否完整）"""
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(bundle_dir, arcname=os.path.basename(os.path.abspath(bundle_dir)))
    digest = hashlib.md5(open(archive_path, "rb").read()).hexdigest()
    _write(archive_path + ".md5", f"{digest}  {os.path.basename(archive_path)}\n")
    return archive_path


def open_bundle(source: str, work_dir: str) -> Tuple[str, Dict[str, Any]]:
    """离线排版的输入可以是采集目录本身，也可以是它打成的 tar.gz

    压缩包解到 work_dir 下以压缩包文件名命名的目录里，解之前先清空这个目录：work_dir 里留着的别的压缩包、
    或者同一份压缩包上一次解开的数据，都不会混进这一次的报告。
    返回 (目录, meta)。目录里没有 meta.json 时 meta 为空（手工拷来的结果文件就是这种）。
    """
    source = os.path.abspath(source)
    if os.path.isdir(source):
        return source, _load_meta_if_any(source)
    if not tarfile.is_tarfile(source):
        raise ValueError(f"不是采集目录也不是 tar.gz 压缩包: {source}")

    target = os.path.join(work_dir, os.path.basename(source))
    shutil.rmtree(target, ignore_errors=True)
    os.makedirs(target)
    with tarfile.open(source, "r:gz") as archive:
        members = _safe_members(archive)
        if hasattr(tarfile, "data_filter"):  # Python 3.12+（以及带安全更新的旧版本）
            # 成员已由 _safe_members 核对过，按包里记录的权限原样解包。不指定 filter 时 Python 3.12 起会报
            # DeprecationWarning，3.14 起默认改用 data 过滤器重写文件权限
            archive.extractall(target, members=members, filter="fully_trusted")
        else:
            archive.extractall(target, members=members)
    tops = sorted(entry for entry in os.listdir(target) if os.path.isdir(os.path.join(target, entry)))
    for top in tops:                      # 优先取带 meta.json 的那个顶层目录
        if os.path.exists(os.path.join(target, top, "meta.json")):
            return os.path.join(target, top), _load_meta_if_any(os.path.join(target, top))
    if len(tops) == 1:
        return os.path.join(target, tops[0]), {}
    return target, {}


def _safe_members(archive) -> List[tarfile.TarInfo]:
    """只解包普通文件和目录，且路径不能越出目标目录"""
    members = []
    for member in archive.getmembers():
        name = os.path.normpath(member.name)
        if os.path.isabs(name) or name == ".." or name.startswith(".." + os.sep):
            raise ValueError(f"压缩包里有越界的路径: {member.name}")
        if member.isfile() or member.isdir():
            members.append(member)
    return members


def _load_meta_if_any(bundle_dir: str) -> Dict[str, Any]:
    """采集目录的 meta.json；不是采集目录（没有这个文件）时返回空字典"""
    path = os.path.join(bundle_dir, "meta.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)
