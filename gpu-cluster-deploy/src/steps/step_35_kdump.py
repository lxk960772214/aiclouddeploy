"""
步骤35: 配置 Kdump 崩溃转储

步骤 19 只是让内核在进程挂死（hung task / softlockup）时 panic；panic 之后把内存转储成 vmcore 的是
这一步配置的 kdump：系统启动后 kexec 把一个"抓取内核"预先加载进预留的内存，panic 时由它接管，
把 /proc/vmcore 经 makedumpfile 压缩、过滤后写到转储目录。

crashkernel 的分档与 aicloud-platform 的 deploy step_10 一致。与它不同的做法，以及为什么要
同时核对几件事才算生效，见 ARCHITECTURE.md 的"step_35"。
"""

import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

from src.config_loader import KdumpConfig
from src.steps.base import BaseStep, StepResult, StepStatus
from src.utils.kdump_spec import crashkernel_for_memory, crashkernel_mib

PACKAGES = ("kdump-tools", "kexec-tools", "makedumpfile")
DEFAULTS_FILE = "/etc/default/kdump-tools"
GRUB_DROPIN = "/etc/default/grub.d/kdump-tools.cfg"
GRUB_CFG = "/boot/grub/grub.cfg"
# 从 /proc/cmdline、grub.cfg 这类文本里找 crashkernel=… 的匹配式（给 grep 用）
TOKEN_RE = 'crashkernel=[^" ]*'
UNREADABLE = "读取不到节点上的 kdump 状态"
# 转储目录所在文件系统的剩余空间低于这个数（KB）时给出提示。压缩后的 vmcore 通常有几百 MB 到几 GB
CRASH_FREE_MIN_KB = 5 * 1024 * 1024


def _q(value: str) -> str:
    """给节点上的 shell 用的引号"""
    return shlex.quote(value)


# 下面几个函数生成在节点上执行的脚本。路径和取值都做成参数：测试时指向临时文件，用本机的 sh 真正执行一遍。
# 脚本只用 POSIX sh 的写法——需要 sudo 时命令是被包在 sh -c "..." 里执行的

def probe_command(crash_dir: str = "/var/crash") -> str:
    """只读：一条命令读出节点上与 kdump 有关的状态，每行一项 KEY=VALUE"""
    return r'''
for p in kdump-tools kexec-tools makedumpfile; do
    if [ "$(dpkg-query -W -f='${Status}' $p 2>/dev/null)" = "install ok installed" ]; then pkg=yes; else pkg=no; fi
    echo "pkg_$p=$pkg"
done
echo "mem_mb=$(awk '/^MemTotal:/ { printf "%d", $2 / 1024 }' /proc/meminfo 2>/dev/null)"
echo "cmdline=$(cat /proc/cmdline 2>/dev/null)"
echo "crash_size=$(cat /sys/kernel/kexec_crash_size 2>/dev/null || echo 0)"
echo "crash_loaded=$(cat /sys/kernel/kexec_crash_loaded 2>/dev/null || echo 0)"
echo "use_kdump=$(sed -n 's/^ *USE_KDUMP=//p' /etc/default/kdump-tools 2>/dev/null | tail -n 1 | tr -d '"')"
echo "coredir=$(sed -n 's/^ *KDUMP_COREDIR=//p' /etc/default/kdump-tools 2>/dev/null | tail -n 1 | tr -d '"')"
echo "service=$(systemctl is-active kdump-tools 2>/dev/null)"
echo "enabled=$(systemctl is-enabled kdump-tools 2>/dev/null)"
echo "grub_tokens=$(grep -o ''' + _q(TOKEN_RE) + " " + _q(GRUB_CFG) + r''' 2>/dev/null | sort -u | tr '\n' ' ')"
echo "mkinitramfs=$(command -v mkinitramfs >/dev/null 2>&1 && echo yes || echo no)"
echo "crash_free_kb=$(df -Pk ''' + _q(crash_dir) + r''' 2>/dev/null | awk 'NR == 2 { print $4 }')"
echo PROBE_DONE
'''


def defaults_command(path: str = DEFAULTS_FILE, crash_dir: str = "/var/crash") -> str:
    """在 kdump 的配置文件里启用 kdump 并设置转储目录

    只动 USE_KDUMP 和 KDUMP_COREDIR 两项：已有的值不对就改，没有就追加，其余内容原样保留。
    转储过滤参数（MAKEDUMP_ARGS）和抓取内核的启动参数用软件包自己的默认值。
    改动之前留一份 .bak（只留第一次改动之前的）。
    """
    return r'''
f=''' + _q(path) + r'''
changed=''
created=no
if [ ! -f "$f" ]; then
    printf '%s\n' '# kdump-tools configuration' > "$f" || { echo "KDUMP_DEFAULTS=FAIL create"; exit 1; }
    created=yes
fi
backup() {
    [ "$created" = yes ] && return 0
    [ -e "$f.bak" ] || cp -p "$f" "$f.bak"
}
set_var() {
    _name=$1
    _value=$2
    if grep -q "^ *${_name}=" "$f"; then
        if grep -q "^ *${_name}=${_value}\$" "$f"; then
            return 0
        fi
        backup || { echo "KDUMP_DEFAULTS=FAIL backup"; return 1; }
        sed -e "s|^ *${_name}=.*|${_name}=${_value}|" "$f" > "$f.tmp" || return 1
        cat "$f.tmp" > "$f" || return 1
        rm -f "$f.tmp"
    else
        backup || { echo "KDUMP_DEFAULTS=FAIL backup"; return 1; }
        printf '%s\n' "${_name}=${_value}" >> "$f" || return 1
    fi
    changed="$changed $_name"
}
set_var USE_KDUMP 1 || { echo "KDUMP_DEFAULTS=FAIL set_var"; exit 1; }
set_var KDUMP_COREDIR ''' + _q('"%s"' % crash_dir) + r''' || { echo "KDUMP_DEFAULTS=FAIL set_var"; exit 1; }
echo "KDUMP_DEFAULTS_CHANGED=${changed# }"
echo KDUMP_DEFAULTS_OK
'''


def grub_command(value: str, dropin: str = GRUB_DROPIN, grub_cfg: str = GRUB_CFG) -> str:
    """让 GRUB 在启动参数里带上 crashkernel=<value>，然后重新生成 grub.cfg

    kdump-tools 软件包自带 /etc/default/grub.d/kdump-tools.cfg（Ubuntu 22.04 / 24.04 里是按内存分档的
    区间写法）。这里只替换这一行里的 crashkernel 值，别的内容不动；文件不存在时按同样的格式新建。
    结束时输出 grub.cfg 里全部 crashkernel 取值，由调用方核对。
    """
    crashkernel_mib(value)
    value = value[:-1] + value[-1].upper()
    return r'''
g=''' + _q(dropin) + r'''
cfg=''' + _q(grub_cfg) + "\ntoken=" + _q("crashkernel=" + value) + r'''
if [ ! -e "$cfg" ]; then echo "KDUMP_GRUB=NO_GRUB_CFG"; exit 0; fi
if ! command -v update-grub >/dev/null 2>&1; then echo "KDUMP_GRUB=NO_UPDATE_GRUB"; exit 0; fi
mkdir -p "$(dirname "$g")" || { echo "KDUMP_GRUB=FAIL mkdir"; exit 1; }
created=no
if [ ! -f "$g" ]; then
    printf '%s\n' '# Kdump: 给抓取内核预留内存。由 gpu-cluster-deploy 步骤 35 维护' > "$g" || { echo "KDUMP_GRUB=FAIL create"; exit 1; }
    created=yes
fi
backup() {
    [ "$created" = yes ] && return 0
    [ -e "$g.bak" ] || cp -p "$g" "$g.bak"
}
cfg_tokens() { grep -o ''' + _q(TOKEN_RE) + " " + _q(grub_cfg) + r''' 2>/dev/null | sort -u | tr '\n' ' '; }
line=$(grep '^GRUB_CMDLINE_LINUX_DEFAULT=' "$g" | head -n 1)
own=$(printf '%s\n' "$line" | grep -o 'crashkernel=[^" ]*' | sort -u | tr '\n' ' ')
changed=no
if [ -z "$line" ]; then
    backup && printf '%s\n' 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT '"$token"'"' >> "$g" || { echo "KDUMP_GRUB=FAIL append"; exit 1; }
    changed=yes
elif [ "$own" != "$token " ]; then
    # 去掉这一行里原有的 crashkernel（可能不止一个），再在结尾的双引号前加上新的
    backup && sed -e '/^GRUB_CMDLINE_LINUX_DEFAULT=/ s/crashkernel=[^" ]*//g' -e '/^GRUB_CMDLINE_LINUX_DEFAULT=/ s/  */ /g' -e '/^GRUB_CMDLINE_LINUX_DEFAULT=/ s/ *"$/ '"$token"'"/' "$g" > "$g.tmp" || { echo "KDUMP_GRUB=FAIL edit"; exit 1; }
    cat "$g.tmp" > "$g" || { echo "KDUMP_GRUB=FAIL edit"; exit 1; }
    rm -f "$g.tmp"
    changed=yes
fi
if [ "$changed" = yes ] || [ "$(cfg_tokens)" != "$token " ]; then
    tmp=$(mktemp) || { echo "KDUMP_GRUB=FAIL mktemp"; exit 1; }
    update-grub > "$tmp" 2>&1
    rc=$?
    tail -n 5 "$tmp"
    rm -f "$tmp"
    if [ "$rc" -ne 0 ]; then echo "KDUMP_GRUB=FAIL update-grub rc=$rc"; exit 1; fi
fi
echo "KDUMP_GRUB_TOKENS=$(cfg_tokens)"
echo "KDUMP_GRUB_CHANGED=$changed"
echo KDUMP_GRUB_OK
'''


def crashdir_command(crash_dir: str) -> str:
    """建转储目录（已有的不改权限），并让 kdump-tools 开机启动"""
    return r'''
d=''' + _q(crash_dir) + r'''
if [ ! -d "$d" ]; then
    mkdir -p "$d" && chmod 1777 "$d" || { echo "KDUMP_DIR=FAIL mkdir"; exit 1; }
fi
if ! systemctl is-enabled kdump-tools >/dev/null 2>&1; then
    systemctl enable kdump-tools || { echo "KDUMP_DIR=FAIL enable"; exit 1; }
fi
echo KDUMP_DIR_OK
'''


def _piped(command: str, lines: int) -> str:
    """命令的输出比较长时：完整输出写进临时文件，只回显最后几行，退出码仍是命令自己的"""
    return ("tmp=$(mktemp) || exit 1\n"
            + command + ' > "$tmp" 2>&1\n'
            "rc=$?\n"
            'tail -n ' + str(lines) + ' "$tmp"\n'
            'rm -f "$tmp"\n'
            "exit $rc\n")


def parse_probe(text: str) -> Dict[str, str]:
    """读出 probe_command 输出的 KEY=VALUE；认不出的行忽略，同名项取第一个"""
    facts = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            facts.setdefault(key, value.strip())
    return facts


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _tail(result: Dict[str, Any], lines: int = 3) -> str:
    """一条命令输出的最后几行，拼成一句话，放进失败原因里（sudo 的密码提示不带进去）"""
    text = (result.get("stderr") or "") + "\n" + (result.get("stdout") or "")
    kept = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("[sudo]")]
    return " | ".join(kept[-lines:])


def crashkernel_tokens(text: str) -> List[str]:
    """一段文本（如 /proc/cmdline）里的 crashkernel=…，按出现顺序（已去重）"""
    seen = []
    for token in re.findall(r"crashkernel=\S+", text or ""):
        if token not in seen:
            seen.append(token)
    return seen


class KdumpSetup(BaseStep):
    """配置 Kdump 崩溃转储"""

    step_id = "35"
    step_name = "配置 Kdump 崩溃转储"
    step_description = "安装 kdump-tools，给抓取内核预留内存（crashkernel），内核崩溃后生成 vmcore"
    requires_sudo = True
    supports_batch = True
    requires_reboot = True  # crashkernel 是内核启动参数，重启后才生效
    can_skip = True  # 崩溃转储是诊断功能，配置失败不应中断后面的部署
    timeout = 600

    def _kdump(self) -> KdumpConfig:
        return getattr(self.versions, "kdump", None) or KdumpConfig()

    def _crashkernel(self, mem_mb) -> str:
        configured = self._kdump().crashkernel
        if configured:
            return configured
        if mem_mb is None:
            # 不知道内存有多大就不猜档位：在 versions.yaml 的 kdump.crashkernel 里直接指定
            raise RuntimeError("读取不到节点的物理内存大小，无法确定 crashkernel；可在 versions.yaml 的 kdump.crashkernel 里直接指定")
        return crashkernel_for_memory(mem_mb)

    def _probe(self, host: str) -> Dict[str, str]:
        result = self.execute_on_host(host, probe_command(self._kdump().crash_dir), sudo=False, log_output=False)
        self._assert_connected(host, result)
        stdout = result.get("stdout", "") or ""
        return parse_probe(stdout) if result.get("success") and "PROBE_DONE" in stdout else {}

    def _evaluate(self, facts: Dict[str, str], target: str) -> Tuple[bool, bool, str]:
        """根据节点上的状态判断，返回 (已生效, 只差重启, 说明)

        "已生效"要同时满足：三个软件包都装了、kdump-tools 已启用并在运行、抓取内核已加载、
        当前内核为它预留的内存不小于 crashkernel 指定的大小。只在内核参数里看到 crashkernel
        不算——crashkernel=1G-:0M 这种写法预留的是 0。
        """
        if not facts:
            return False, False, UNREADABLE
        crash_dir = self._kdump().crash_dir
        problems = ["没有安装 " + p for p in PACKAGES if facts.get("pkg_" + p) != "yes"]
        if facts.get("use_kdump") != "1":
            problems.append("/etc/default/kdump-tools 里没有启用 kdump（USE_KDUMP 不是 1）")
        if (facts.get("coredir") or "/var/crash") != crash_dir:
            problems.append("转储目录不是 {}（当前: {}）".format(crash_dir, facts.get("coredir") or "/var/crash"))
        token = "crashkernel=" + target
        if token not in (facts.get("grub_tokens") or "").split():
            problems.append("GRUB 的启动参数里没有 " + token)
        if problems:
            return False, False, "；".join(problems)

        needed_bytes = int(crashkernel_mib(target) * 1024 * 1024)
        size = _int(facts.get("crash_size")) or 0
        running = crashkernel_tokens(facts.get("cmdline") or "")
        if size < needed_bytes:
            reserved = "当前内核预留了 {} MB（{}）".format(size >> 20, " ".join(running) or "内核参数里没有 crashkernel")
            if running != [token]:
                # 配置已经写进 GRUB，正在运行的内核还是旧的启动参数
                return False, True, "kdump 已配置，" + token + " 重启后才生效（" + reserved + "）"
            return False, False, (reserved + "，小于 " + token + " 的要求；内核参数里有别的 crashkernel 设置，"
                                  "或者这颗内核没有按它预留（dmesg | grep -i crashkernel 可以看到原因）")
        if facts.get("crash_loaded") != "1":
            return False, False, "已预留 {} MB 给抓取内核，但抓取内核没有加载（kdump-tools 服务: {}）".format(
                size >> 20, facts.get("service") or "未知")
        if facts.get("service") != "active":
            return False, False, "抓取内核已加载，但 kdump-tools 服务没有运行（{}），重启后不会自动加载".format(
                facts.get("service") or "未知")
        return True, False, "kdump 已生效（{}，预留 {} MB，抓取内核已加载）".format(
            " ".join(running) or token, size >> 20)

    # ------------------------------------------------------------------ 生命周期
    def is_configured(self, host: str) -> tuple:
        """kdump 在当前运行的内核上已经生效才算已配置；只差重启时返回 False，waiting_for_reboot() 返回 True"""
        if not self._kdump().enabled:
            return True, "kdump.enabled 为 false，无需配置"
        try:
            facts = self._probe(host)
            if not facts:
                return False, UNREADABLE
            effective, _, reason = self._evaluate(facts, self._crashkernel(_int(facts.get("mem_mb"))))
        except RuntimeError as e:
            return False, str(e)
        return effective, reason

    def waiting_for_reboot(self, host: str) -> bool:
        if not self._kdump().enabled:
            return False
        facts = self._probe(host)
        if not facts:
            return False
        _, waiting, _ = self._evaluate(facts, self._crashkernel(_int(facts.get("mem_mb"))))
        return waiting

    def execute(self, hosts: List[str]) -> StepResult:
        """在每台节点上安装并配置 kdump"""
        if not self._kdump().enabled:
            return StepResult(step_id=self.step_id, step_name=self.step_name, status=StepStatus.SKIPPED,
                              message="kdump.enabled 为 false，未配置 kdump")
        return self._summarize(self._run_on_hosts_parallel(hosts, self._configure_host))

    def post_check(self, hosts: List[str]) -> bool:
        """只读复查：配置是否都已写入节点（不要求已经重启）"""
        ok = True
        for host in hosts:
            try:
                facts = self._probe(host)
                effective, waiting, reason = self._evaluate(facts, self._crashkernel(_int(facts.get("mem_mb"))))
            except RuntimeError as e:
                effective, waiting, reason = False, False, str(e)
            if not (effective or waiting):
                ok = False
                self.logger.error(f"[{self.step_id}] [{host}] 后置检查没有通过: {reason}")
        return ok

    # ------------------------------------------------------------------ 单台节点的配置过程
    def _configure_host(self, host: str) -> Dict[str, Any]:
        out = {"host": host, "success": False, "effective": False, "waiting_reboot": False,
               "crashkernel": None, "reason": "", "warnings": [], "error": None}

        def fail(message: str, *details: str) -> Dict[str, Any]:
            detail = " / ".join(d for d in details if d)
            out["error"] = message + ("（" + detail + "）" if detail else "")
            self.logger.error(f"[{self.step_id}] [{host}] {out['error']}")
            return out

        try:
            facts = self._probe(host)
            if not facts:
                return fail(UNREADABLE)
            target = self._crashkernel(_int(facts.get("mem_mb")))
        except RuntimeError as e:
            return fail(str(e))
        out["crashkernel"] = target
        crash_dir = self._kdump().crash_dir

        # 1. 软件包。makedumpfile 只是 kdump-tools 的推荐安装项：不装它服务照样显示启动成功，
        #    但崩溃时写不出转储，所以装完后三个包要逐个核对
        missing = [p for p in PACKAGES if facts.get("pkg_" + p) != "yes"]
        if missing:
            error = self._install_packages(host, missing)
            if error:
                return fail(error)
            facts = self._probe(host)
            missing = [p for p in PACKAGES if facts.get("pkg_" + p) != "yes"]
            if missing:
                return fail("安装之后仍然缺少 " + " ".join(missing) + "，apt 的输出见上方日志",
                            "节点连不上软件源时：在能联网的机器上下载这几个包及其依赖的 deb，传到节点上用 dpkg -i 安装后重跑本步骤")
        if facts.get("mkinitramfs") != "yes":
            return fail("节点上没有 mkinitramfs（initramfs-tools），生成不了抓取内核的 initrd")

        changed = []

        # 2. 启用 kdump、设置转储目录
        result = self.execute_on_host(host, defaults_command(DEFAULTS_FILE, crash_dir), sudo=True)
        self._assert_connected(host, result)
        output = result.get("stdout", "") or ""
        if not result.get("success") or "KDUMP_DEFAULTS_OK" not in output:
            return fail("写入 /etc/default/kdump-tools 失败", _tail(result))
        changed += ["kdump 配置 " + line.split("=", 1)[1].strip() for line in output.splitlines()
                    if line.startswith("KDUMP_DEFAULTS_CHANGED=") and line.split("=", 1)[1].strip()]

        # 3. GRUB 的启动参数里带上 crashkernel
        result = self.execute_on_host(host, grub_command(target), sudo=True, timeout=300)
        self._assert_connected(host, result)
        output = result.get("stdout", "") or ""
        if not result.get("success") or "KDUMP_GRUB_OK" not in output:
            if "KDUMP_GRUB=NO_GRUB_CFG" in output:
                return fail("节点不是用 GRUB 启动的（没有 " + GRUB_CFG + "），这一步没法设置 crashkernel；"
                            "请在节点的引导程序里手动加上 crashkernel=" + target)
            if "KDUMP_GRUB=NO_UPDATE_GRUB" in output:
                return fail("节点上没有 update-grub 命令（没有安装 grub-common）")
            return fail("设置 GRUB 失败", _tail(result, 6))
        token = "crashkernel=" + target
        tokens_line = next((line for line in output.splitlines() if line.startswith("KDUMP_GRUB_TOKENS=")), "")
        tokens = set(tokens_line.split("=", 1)[1].split()) if tokens_line else set()
        if token not in tokens:
            return fail("update-grub 之后 " + GRUB_CFG + " 里仍然没有 " + token,
                        "当前: " + (" ".join(sorted(tokens)) or "没有 crashkernel 参数"))
        others = sorted(t for t in tokens if t != token)
        if others:
            out["warnings"].append(
                "GRUB 里除了 {} 还有 {}（来自其它配置，例如 /etc/default/grub）；重启后以内核实际预留的大小为准".format(
                    token, " ".join(others)))
        if "KDUMP_GRUB_CHANGED=yes" in output:
            changed.append("GRUB")

        # 4. 转储目录，以及开机启动
        result = self.execute_on_host(host, crashdir_command(crash_dir), sudo=True)
        self._assert_connected(host, result)
        if not result.get("success") or "KDUMP_DIR_OK" not in (result.get("stdout") or ""):
            return fail("创建转储目录或设置开机启动失败", _tail(result))

        # 5. 当前内核已经预留了内存（重启过）才能加载抓取内核；还没重启的节点等下次开机时自动加载
        facts = self._probe(host)
        needed_bytes = int(crashkernel_mib(target) * 1024 * 1024)
        if (_int(facts.get("crash_size")) or 0) >= needed_bytes and (
                changed or facts.get("crash_loaded") != "1" or facts.get("service") != "active"):
            result = self.execute_on_host(host, _piped("systemctl restart kdump-tools", 20), sudo=True)
            self._assert_connected(host, result)
            if not result.get("success"):
                self.logger.warning(f"[{self.step_id}] [{host}] 重启 kdump-tools 服务的命令没有成功: {_tail(result, 6)}")

        # 6. 复查
        facts = self._probe(host)
        effective, waiting, reason = self._evaluate(facts, target)
        out["reason"] = reason
        if not (effective or waiting):
            journal = self.execute_on_host(host, "journalctl -u kdump-tools -n 15 --no-pager 2>&1 | tail -n 15",
                                           sudo=True, log_output=False)
            if journal.get("success") and (journal.get("stdout") or "").strip():
                self.logger.error(f"[{self.step_id}] [{host}] kdump-tools 最近的日志:\n{journal['stdout'].rstrip()}")
            return fail(reason)

        out["success"] = True
        out["effective"] = effective
        out["waiting_reboot"] = waiting
        free_kb = _int(facts.get("crash_free_kb"))
        if free_kb is not None and free_kb < CRASH_FREE_MIN_KB:
            out["warnings"].append(
                "转储目录 {} 所在的文件系统只剩 {:.1f} GB，空间不够时转储会中途失败".format(crash_dir, free_kb / 1048576))
        return out

    def _simulate_install(self, host: str, names: str) -> str:
        result = self.execute_on_host(host, "apt-get -s install " + names + " 2>&1", sudo=True, log_output=False)
        self._assert_connected(host, result)
        return (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")

    def _install_packages(self, host: str, packages: List[str]) -> Optional[str]:
        """安装缺少的软件包；装不了时返回原因，装好了返回 None"""
        names = " ".join(packages)
        plan = self._simulate_install(host, names)
        if "Unable to locate package" in plan:
            # 节点上的软件源清单是旧的，或者从来没有拉取过：刷新之后再模拟一次
            result = self.execute_on_host(host, _piped("apt-get update", 8), sudo=True, timeout=900, log_output=False)
            self._assert_connected(host, result)
            if not result.get("success"):
                return ("无法刷新软件源（apt-get update 失败）: " + _tail(result)
                        + "；检查节点能不能访问软件源（node_proxy 的代理、apt_mirror 的源）")
            plan = self._simulate_install(host, names)
        removing = self.removed_packages(plan)
        if removing:
            return ("安装 {} 需要卸载其他软件包，已拒绝安装: {}；多半是与网络驱动自带的软件包冲突，"
                    "请人工查看 apt-get -s install {} 的输出").format(names, ", ".join(removing[:5]), names)
        self.logger.info(f"[{self.step_id}] [{host}] 安装 {names}")
        result = self.execute_on_host(
            host,
            _piped("export DEBIAN_FRONTEND=noninteractive && apt-get -y -o Dpkg::Options::=--force-confdef "
                   "-o Dpkg::Options::=--force-confold install " + names, 40),
            sudo=True, timeout=1800)
        self._assert_connected(host, result)
        if not result.get("success"):
            return "安装 " + names + " 失败: " + _tail(result, 6)
        return None

    def _summarize(self, results: Dict[str, Dict[str, Any]]) -> StepResult:
        successful = [h for h, r in results.items() if r.get("success")]
        waiting = [h for h in successful if results[h].get("waiting_reboot")]
        failed = [h for h in results if h not in successful]
        warnings = []
        for host, r in results.items():
            if host in failed:
                continue
            for text in r.get("warnings") or []:
                warnings.append(f"[{host}] {text}")
                self.logger.warning(f"[{self.step_id}] [{host}] {text}")
            line = f"[{host}] {r.get('reason')}"
            if host in waiting:
                self.logger.warning(f"[{self.step_id}] {line}；需要重启")
            else:
                self.logger.info(f"[{self.step_id}] {line}")
        if waiting:
            warnings.append("crashkernel 是内核启动参数，重启节点后才生效；重启后再运行一次本步骤（或 --step 99）验证")
        if failed:
            message = f"kdump 配置失败 {len(failed)}/{len(results)} 台"
        elif waiting:
            message = f"kdump 已配置 {len(results)} 台，其中 {len(waiting)} 台要重启后才生效"
        else:
            message = f"kdump 已生效: {len(successful)}/{len(results)} 台"
        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS if not failed else StepStatus.FAILED,
            message=message,
            details={"hosts": results},
            errors=[f"[{h}] {results[h].get('error') or '未知错误'}" for h in failed],
            warnings=warnings,
        )
