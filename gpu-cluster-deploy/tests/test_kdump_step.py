"""
步骤 35（Kdump 崩溃转储）的测试（离线）

一部分用假节点按命令内容给出应答，检查这一步发出了哪些命令、怎样判定成败。
另一部分把要发到节点上执行的脚本拿到本机的 sh / dash 里真正执行一遍（路径换成临时目录）：
脚本里的引号、转义写错时，要到节点上才报错，假的应答查不出来。
样本文件的内容取自 Ubuntu 22.04 的 kdump-tools 软件包（1:1.10.5ubuntu2）。
"""

import os
import shutil
import subprocess
from unittest.mock import Mock

import pytest

from src.config_loader import ConfigLoader, VersionsConfig
from src.models.cluster import ClusterConfig, NodeConfig
from src.ssh_manager import SSHResult
from src.steps import ALL_STEPS, STEP_MAP
from src.steps import step_35_kdump as kdump
from src.steps.base import StepStatus
from src.steps.step_final_verification import CheckStatus, FinalVerification
from src.utils import kdump_spec
from tests.test_test_steps import FakeNode

HOST = "10.20.48.3"
PACKAGES = "kdump-tools kexec-tools makedumpfile"

# /etc/default/kdump-tools 由安装脚本从 /usr/share/kdump-tools/kdump-tools.conf 生成，节选
PACKAGED_DEFAULTS = """# kdump-tools configuration
# ---------------------------------------------------------------------------
# USE_KDUMP - controls kdump will be configured
#     0 - kdump kernel will not be loaded
#     1 - kdump kernel will be loaded and kdump is configured
#
USE_KDUMP=1


# ---------------------------------------------------------------------------
KDUMP_KERNEL=/var/lib/kdump/vmlinuz
KDUMP_INITRD=/var/lib/kdump/initrd.img


# ---------------------------------------------------------------------------
KDUMP_COREDIR="/var/crash"
#KDUMP_FAIL_CMD="reboot -f"
#KDUMP_DUMP_DMESG=

# ---------------------------------------------------------------------------
#MAKEDUMP_ARGS="-c -d 31"
#KDUMP_CMDLINE_APPEND="reset_devices systemd.unit=kdump-tools-dump.service nr_cpus=1 irqpoll usbcore.nousb"
"""

# kdump-tools 软件包自带的 /etc/default/grub.d/kdump-tools.cfg（22.04 / 24.04 与 20.04 各一行）
STOCK_DROPIN_2204 = ('GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=2G-4G:320M,'
                     '4G-32G:512M,32G-64G:1024M,64G-128G:2048M,128G-:4096M"\n')
STOCK_DROPIN_2004 = 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=512M-:192M"\n'


def make_step(rules, versions=None):
    node = FakeNode(rules)
    ssh = Mock()

    def execute_on_host(host, command, **kwargs):
        rc, stdout = node.run(command)
        return SSHResult(success=rc == 0, exit_code=rc, stdout=stdout, stderr="", host=host, command=command)

    ssh.execute_on_host = execute_on_host
    config = ClusterConfig(nodes=[NodeConfig(hostname="gpu03", ip=HOST, username="root")])
    step = kdump.KdumpSetup(config=config, ssh_manager=ssh, batch_executor=None, logger=Mock(),
                            versions=versions or VersionsConfig())
    step.node = node
    return step


def probe(**overrides):
    """一条节点状态的输出（probe_command 的格式）；默认是一台 1 TB 内存、kdump 已经生效的节点"""
    facts = {
        "pkg_kdump-tools": "yes", "pkg_kexec-tools": "yes", "pkg_makedumpfile": "yes",
        "mem_mb": "1032000",
        "cmdline": "BOOT_IMAGE=/boot/vmlinuz-5.15.0-122-generic root=UUID=x ro crashkernel=2G",
        "crash_size": "2147483648", "crash_loaded": "1",
        "use_kdump": "1", "coredir": "/var/crash",
        "service": "active", "enabled": "enabled",
        "grub_tokens": "crashkernel=2G ",
        "mkinitramfs": "yes", "crash_free_kb": "200000000",
    }
    facts.update(overrides)
    return "".join(f"{key}={value}\n" for key, value in facts.items()) + "PROBE_DONE\n"


# 一台从没配置过 kdump 的 1 TB 节点，随着这一步的推进依次经过的状态
NOT_INSTALLED = {"pkg_kdump-tools": "no", "pkg_kexec-tools": "no", "pkg_makedumpfile": "no", "crash_size": "0",
                 "crash_loaded": "0", "use_kdump": "", "coredir": "", "service": "inactive", "enabled": "disabled",
                 "grub_tokens": "", "cmdline": "BOOT_IMAGE=/boot/vmlinuz-5.15.0-122-generic root=UUID=x ro"}
INSTALLED = dict(NOT_INSTALLED, **{"pkg_kdump-tools": "yes", "pkg_kexec-tools": "yes", "pkg_makedumpfile": "yes"})
CONFIGURED_NOT_REBOOTED = dict(INSTALLED, use_kdump="1", coredir="/var/crash", enabled="enabled",
                               grub_tokens="crashkernel=2G ")
CONFIGURED_REBOOTED = dict(NOT_INSTALLED, **{"pkg_kdump-tools": "yes", "pkg_kexec-tools": "yes",
                                             "pkg_makedumpfile": "yes"},
                           use_kdump="1", coredir="/var/crash", enabled="enabled", grub_tokens="crashkernel=2G ",
                           cmdline="root=UUID=x ro crashkernel=2G", crash_size="2147483648",
                           crash_free_kb="200000000")

# 假节点对各个命令的应答（按命令内容匹配）
STEP_OUTPUTS = [
    ("apt-get -s install", "Reading package lists... Done\n", 0),
    ("apt-get -y -o Dpkg", "Setting up kdump-tools...\n", 0),
    ("set_var USE_KDUMP", "KDUMP_DEFAULTS_CHANGED=USE_KDUMP KDUMP_COREDIR\nKDUMP_DEFAULTS_OK\n", 0),
    ("cfg_tokens", "KDUMP_GRUB_TOKENS=crashkernel=2G \nKDUMP_GRUB_CHANGED=yes\nKDUMP_GRUB_OK\n", 0),
    ("KDUMP_DIR", "KDUMP_DIR_OK\n", 0),
    ("systemctl restart kdump-tools", "", 0),
]


# ---------------------------------------------------------------------------
# crashkernel 的分档规则与配置
# ---------------------------------------------------------------------------
class TestCrashkernelRule:
    def test_size_follows_memory_tier(self):
        sizes = [kdump_spec.crashkernel_for_memory(mb) for mb in (1024, 2048, 4096, 16384, 65536, 1032000)]
        assert sizes == ["128M", "256M", "512M", "1024M", "2G", "2G"]

    def test_sizes_convert_to_mib(self):
        assert kdump_spec.crashkernel_mib("2G") == 2048
        assert kdump_spec.crashkernel_mib("512M") == 512
        with pytest.raises(ValueError):
            kdump_spec.crashkernel_mib("128G-:4096M")

    def test_config_defaults_and_overrides(self, tmp_path):
        def load(text):
            path = tmp_path / "versions.yaml"
            path.write_text(text)
            return ConfigLoader(str(tmp_path)).load_versions_config(path.name).kdump

        default = load("cuda: {}\n")
        assert (default.enabled, default.crashkernel, default.crash_dir) == (True, None, "/var/crash")
        explicit = load("kdump:\n  enabled: false\n  crashkernel: 4g\n  crash_dir: /data/crash\n")
        assert (explicit.enabled, explicit.crashkernel, explicit.crash_dir) == (False, "4G", "/data/crash")
        assert load("kdump:\n  crashkernel: auto\n").crashkernel is None

    @pytest.mark.parametrize("text, message", [
        ("kdump:\n  crashkernel: 128G-:4096M\n", "crashkernel"),
        ("kdump:\n  crash_kernel: 2G\n", "不支持的字段"),
        ("kdump:\n  crash_dir: var/crash\n", "绝对路径"),
        ("kdump:\n  crash_dir: /var/crash;rm -rf /\n", "绝对路径"),
    ])
    def test_wrong_values_are_rejected_when_loading(self, tmp_path, text, message):
        path = tmp_path / "versions.yaml"
        path.write_text(text)
        with pytest.raises(ValueError, match=message):
            ConfigLoader(str(tmp_path)).load_versions_config(path.name)


# ---------------------------------------------------------------------------
# 读节点状态、判断是否生效
# ---------------------------------------------------------------------------
class TestVerdict:
    def test_ready_node_is_configured(self):
        step = make_step([("PROBE_DONE", probe(), 0)])
        assert step.is_configured(HOST)[0] is True
        assert step.waiting_for_reboot(HOST) is False

    def test_crashkernel_without_reserved_memory_is_not_effective(self):
        # DGX 出厂镜像的写法：内核参数里有 crashkernel，预留的却是 0
        step = make_step([("PROBE_DONE", probe(cmdline="root=UUID=x ro crashkernel=1G-:0M", crash_size="0",
                                               crash_loaded="0", service="inactive"), 0)])
        configured, reason = step.is_configured(HOST)
        assert configured is False
        assert step.waiting_for_reboot(HOST) is True
        assert "重启后才生效" in reason

    def test_disabled_in_defaults_file(self):
        step = make_step([("PROBE_DONE", probe(use_kdump="0"), 0)])
        configured, reason = step.is_configured(HOST)
        assert (configured, step.waiting_for_reboot(HOST)) == (False, False)
        assert "USE_KDUMP" in reason

    def test_missing_package(self):
        step = make_step([("PROBE_DONE", probe(pkg_makedumpfile="no"), 0)])
        configured, reason = step.is_configured(HOST)
        assert configured is False
        assert "makedumpfile" in reason

    @pytest.mark.parametrize("state, expected", [
        (dict(crash_loaded="0", service="failed"), "抓取内核没有加载"),
        (dict(crash_loaded="1", service="inactive"), "没有运行"),
        (dict(crash_size="268435456"), "小于"),   # 内核参数已是 2G，实际只预留了 256 MB
    ])
    def test_reserved_but_not_working(self, state, expected):
        step = make_step([("PROBE_DONE", probe(**state), 0)])
        configured, reason = step.is_configured(HOST)
        assert (configured, step.waiting_for_reboot(HOST)) == (False, False)
        assert expected in reason

    def test_state_cannot_be_read(self):
        step = make_step([("PROBE_DONE", "bash: dpkg-query: command not found\n", 127)])
        assert step.is_configured(HOST) == (False, "读取不到节点上的 kdump 状态")

    def test_disabled_by_configuration_needs_nothing(self):
        versions = VersionsConfig()
        versions.kdump.enabled = False
        step = make_step([], versions=versions)
        assert step.is_configured(HOST) == (True, "kdump.enabled 为 false，无需配置")
        assert step.execute([HOST]).status is StepStatus.SKIPPED

    def test_already_effective_node_is_skipped_by_the_framework(self):
        step = make_step([("PROBE_DONE", probe(), 0)])
        assert step.run([HOST]).status is StepStatus.SKIPPED


# ---------------------------------------------------------------------------
# 单台节点的配置过程
# ---------------------------------------------------------------------------
class TestConfigureHost:
    def test_fresh_node_is_configured_and_waits_for_reboot(self):
        step = make_step(STEP_OUTPUTS + [("PROBE_DONE", [probe(**NOT_INSTALLED), probe(**INSTALLED),
                                                        probe(**CONFIGURED_NOT_REBOOTED),
                                                        probe(**CONFIGURED_NOT_REBOOTED)], 0)])
        result = step._configure_host(HOST)

        assert result["success"] is True
        assert (result["effective"], result["waiting_reboot"], result["crashkernel"]) == (False, True, "2G")
        assert step.node.issued("apt-get -s install " + PACKAGES)
        assert step.node.issued("DEBIAN_FRONTEND=noninteractive && apt-get -y")
        assert step.node.issued("set_var USE_KDUMP 1")
        assert step.node.issued('set_var KDUMP_COREDIR \'"/var/crash"\'')
        assert step.node.issued("cfg_tokens")                       # GRUB
        assert step.node.issued("systemctl enable kdump-tools")     # 开机启动
        # 还没有预留内存，不在这里启动服务：抓取内核要到重启之后才能加载
        assert not step.node.issued("systemctl restart kdump-tools")

    def test_installed_packages_are_not_installed_again(self):
        step = make_step(STEP_OUTPUTS + [("PROBE_DONE", [probe(**CONFIGURED_NOT_REBOOTED)] * 4, 0)])
        assert step._configure_host(HOST)["success"] is True
        assert not step.node.issued("apt-get")

    def test_apt_plan_that_removes_packages_is_refused(self):
        plan = ("The following packages will be REMOVED:\n  libmft1\n  kexec-tools\n"
                "Remv libmft1 [1:4.14.0-128] kexec-tools [1:2.0.10-1ubuntu2]\n")
        step = make_step([("apt-get -s install", plan, 0),
                          ("PROBE_DONE", [probe(**NOT_INSTALLED), probe(**NOT_INSTALLED)], 0)])
        result = step._configure_host(HOST)

        assert result["success"] is False
        assert "已拒绝安装" in result["error"] and "libmft1" in result["error"]
        assert not step.node.issued("apt-get -y")

    def test_stale_package_lists_are_refreshed_once(self):
        step = make_step([("apt-get -s install", ["E: Unable to locate package kdump-tools\n", "Inst kdump-tools\n"], 0),
                          ("apt-get update", "Reading package lists... Done\n", 0),
                          ("PROBE_DONE", [probe(**NOT_INSTALLED), probe(**INSTALLED), probe(**CONFIGURED_NOT_REBOOTED),
                                          probe(**CONFIGURED_NOT_REBOOTED)], 0)] + STEP_OUTPUTS)
        assert step._configure_host(HOST)["success"] is True
        assert len(step.node.issued("apt-get update")) == 1
        assert len(step.node.issued("apt-get -s install")) == 2

    def test_package_still_missing_after_install_fails_the_node(self):
        step = make_step(STEP_OUTPUTS + [("PROBE_DONE", [probe(**NOT_INSTALLED), probe(**dict(INSTALLED, pkg_makedumpfile="no")),
                                                        probe(**INSTALLED), probe(**INSTALLED)], 0)])
        result = step._configure_host(HOST)

        assert result["success"] is False
        assert "makedumpfile" in result["error"] and "dpkg -i" in result["error"]
        assert not step.node.issued("set_var USE_KDUMP")

    def test_install_failure_name_the_packages(self):
        step = make_step([("apt-get -s install", "", 0), ("apt-get -y -o Dpkg", "E: Unable to fetch some archives\n", 100),
                          ("PROBE_DONE", probe(**NOT_INSTALLED), 0)])
        result = step._configure_host(HOST)
        assert result["success"] is False
        assert "安装 " + PACKAGES + " 失败" in result["error"]

    def test_node_without_initramfs_tools_fails(self):
        step = make_step([("PROBE_DONE", probe(mkinitramfs="no"), 0)])
        assert "mkinitramfs" in step._configure_host(HOST)["error"]

    def test_update_grub_failure(self):
        step = make_step([("cfg_tokens", "Generating grub configuration file ...\nKDUMP_GRUB=FAIL update-grub rc=1\n", 1)]
                         + STEP_OUTPUTS + [("PROBE_DONE", probe(**CONFIGURED_NOT_REBOOTED), 0)])
        result = step._configure_host(HOST)
        assert result["success"] is False
        assert "设置 GRUB 失败" in result["error"] and "rc=1" in result["error"]

    def test_grub_without_the_target_token_fails(self):
        tokens = "KDUMP_GRUB_TOKENS=crashkernel=256M \nKDUMP_GRUB_CHANGED=yes\nKDUMP_GRUB_OK\n"
        step = make_step([("cfg_tokens", tokens, 0)] + STEP_OUTPUTS + [("PROBE_DONE", probe(**CONFIGURED_NOT_REBOOTED), 0)])
        result = step._configure_host(HOST)
        assert result["success"] is False
        assert "仍然没有 crashkernel=2G" in result["error"]

    def test_extra_crashkernel_from_other_grub_config_is_reported(self):
        tokens = "KDUMP_GRUB_TOKENS=crashkernel=1G crashkernel=2G \nKDUMP_GRUB_CHANGED=yes\nKDUMP_GRUB_OK\n"
        step = make_step([("cfg_tokens", tokens, 0)] + STEP_OUTPUTS + [("PROBE_DONE", probe(**CONFIGURED_NOT_REBOOTED), 0)])
        result = step._configure_host(HOST)
        assert result["success"] is True
        assert any("crashkernel=1G" in w for w in result["warnings"])

    def test_rebooted_node_gets_the_service_started(self):
        loaded = dict(CONFIGURED_REBOOTED, crash_loaded="1", service="active")
        step = make_step(STEP_OUTPUTS + [("PROBE_DONE", [probe(**CONFIGURED_REBOOTED), probe(**loaded),
                                                        probe(**loaded)], 0)])
        result = step._configure_host(HOST)

        assert (result["success"], result["effective"], result["waiting_reboot"]) == (True, True, False)
        assert step.node.issued("systemctl restart kdump-tools")

    def test_service_that_does_not_load_the_crash_kernel_fails_with_journal(self):
        # 预留了内存，服务也在跑，但抓取内核没有加载
        broken = dict(CONFIGURED_REBOOTED, crash_loaded="0")
        step = make_step(STEP_OUTPUTS + [("journalctl -u kdump-tools", "failed with 'No such file or directory'\n", 0),
                                         ("PROBE_DONE", [probe(**broken)] * 3, 0)])
        result = step._configure_host(HOST)

        assert (result["success"], result["waiting_reboot"]) == (False, False)
        assert "抓取内核没有加载" in result["error"]
        assert step.node.issued("journalctl -u kdump-tools")

    def test_small_free_space_is_a_warning(self):
        configured = dict(CONFIGURED_NOT_REBOOTED, crash_free_kb="1048576")
        step = make_step(STEP_OUTPUTS + [("PROBE_DONE", [probe(**configured)] * 4, 0)])
        result = step._configure_host(HOST)
        assert result["success"] is True
        assert any("只剩 1.0 GB" in w for w in result["warnings"])

    def test_summary_counts_each_host(self):
        step = make_step([])
        results = {
            "a": {"success": True, "effective": True, "waiting_reboot": False, "reason": "kdump 已生效", "warnings": []},
            "b": {"success": True, "effective": False, "waiting_reboot": True, "reason": "等待重启", "warnings": ["w"]},
            "c": {"success": False, "effective": False, "waiting_reboot": False, "reason": "", "error": "安装失败"},
        }
        result = step._summarize(results)
        assert (result.success, len(result.errors)) == (False, 1)
        assert "失败 1/3 台" in result.message
        assert any("[b] w" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# 节点上执行的脚本：拿到本机真正执行一遍
# ---------------------------------------------------------------------------
DASH = shutil.which("dash")
SHELLS = ["/bin/sh", "/bin/bash"] + ([DASH] if DASH else [])


class TestGeneratedCommandsParse:
    """发到节点上的每一条命令都要能通过 shell 的语法检查

    引号没有配对这类错误，假节点看不出来（它只按命令里的字样应答），到了节点上才是语法错误。
    """
    COMMANDS = [
        kdump.probe_command(), kdump.probe_command("/data/crash dir"),
        kdump.defaults_command(), kdump.defaults_command("/etc/default/kdump tools", "/data/crash"),
        kdump.grub_command("2G"), kdump.crashdir_command("/var/crash"),
        kdump._piped("systemctl restart kdump-tools", 20),
        kdump._piped("export DEBIAN_FRONTEND=noninteractive && apt-get -y install kdump-tools", 40),
        "apt-get -s install " + PACKAGES + " 2>&1",
        "journalctl -u kdump-tools -n 15 --no-pager 2>&1 | tail -n 15",
    ]

    @pytest.mark.parametrize("shell", SHELLS)
    def test_plain(self, shell):
        for command in self.COMMANDS:
            done = subprocess.run([shell, "-n", "-c", command], capture_output=True, text=True)
            assert done.returncode == 0, f"{shell}: {done.stderr}\n{command}"

    def test_wrapped_in_sudo(self):
        for command in self.COMMANDS:
            done = subprocess.run(["/bin/bash", "-n", "-c", wrapped_in_sudo(command)], capture_output=True, text=True)
            assert done.returncode == 0, f"{done.stderr}\n{command}"


def run_script(shell, script, env=None):
    done = subprocess.run([shell, "-c", script], capture_output=True, text=True, env=env)
    return done.returncode, done.stdout, done.stderr


def wrapped_in_sudo(command):
    """按 SSHConnection.execute 的做法把命令包进 sudo；sudo 换成不提权的替身，其余不变"""
    escaped = command.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$')
    return "sudo() { [ \"$1\" = -S ] && shift; \"$@\"; }\necho 'password' | sudo -S sh -c \"" + escaped + "\""


def env_with_fake_tools(tmp_path, **tools):
    """在 PATH 最前面放几个替代命令（update-grub、systemctl），返回环境变量"""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in tools.items():
        path = bindir / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    env["FAKE_DROPIN"] = str(tmp_path / "grub.d" / "kdump-tools.cfg")
    env["FAKE_DST"] = str(tmp_path / "grub.cfg")
    return env


# 替代 update-grub：照搬真正的行为里这里关心的那一点——把 grub.d 配置里的 crashkernel 带到内核启动行后面
FAKE_UPDATE_GRUB = r'''token=$(grep -o 'crashkernel=[^" ]*' "$FAKE_DROPIN" | tr '\n' ' ')
printf 'menuentry Ubuntu {\n\tlinux\t/boot/vmlinuz-5.15 root=UUID=x ro %s\n}\n' "$token" > "$FAKE_DST"
'''


@pytest.mark.parametrize("shell", SHELLS)
class TestDefaultsScript:
    def test_packaged_file_keeps_everything_but_the_dump_directory(self, shell, tmp_path):
        conf = tmp_path / "kdump-tools"
        conf.write_text(PACKAGED_DEFAULTS)
        script = kdump.defaults_command(str(conf), "/data/crash")

        rc, out, err = run_script(shell, script)

        assert (rc, "KDUMP_DEFAULTS_OK" in out) == (0, True)
        assert "KDUMP_DEFAULTS_CHANGED=USE_KDUMP KDUMP_COREDIR" not in out   # USE_KDUMP 本来就是 1
        text = conf.read_text()
        assert text.count("KDUMP_COREDIR=") == 1 and 'KDUMP_COREDIR="/data/crash"' in text
        # 其余内容原样保留
        for kept in ("#MAKEDUMP_ARGS=\"-c -d 31\"", "KDUMP_KERNEL=/var/lib/kdump/vmlinuz"):
            assert kept in text
        assert conf.with_suffix(".bak").read_text() == PACKAGED_DEFAULTS

    def test_disabled_kdump_is_enabled_and_backed_up(self, shell, tmp_path):
        conf = tmp_path / "kdump-tools"
        conf.write_text(PACKAGED_DEFAULTS.replace("USE_KDUMP=1", "USE_KDUMP=0"))
        rc, out, _ = run_script(shell, kdump.defaults_command(str(conf), "/var/crash"))

        assert rc == 0
        assert "KDUMP_DEFAULTS_CHANGED=USE_KDUMP" in out
        text = conf.read_text()
        assert "USE_KDUMP=1" in text and "USE_KDUMP=0" not in text
        assert "USE_KDUMP=0" in conf.with_suffix(".bak").read_text()

    def test_missing_file_is_created_without_backup(self, shell, tmp_path):
        conf = tmp_path / "kdump-tools"
        rc, out, _ = run_script(shell, kdump.defaults_command(str(conf), "/var/crash"))

        assert rc == 0
        assert conf.read_text() == "# kdump-tools configuration\nUSE_KDUMP=1\nKDUMP_COREDIR=\"/var/crash\"\n"
        assert not conf.with_suffix(".bak").exists()

    def test_second_run_changes_nothing_and_keeps_the_first_backup(self, shell, tmp_path):
        conf = tmp_path / "kdump-tools"
        conf.write_text(PACKAGED_DEFAULTS)
        first = kdump.defaults_command(str(conf), "/data/crash")
        assert run_script(shell, first)[0] == 0
        backup = conf.with_suffix(".bak").read_text()

        rc, out, _ = run_script(shell, first)

        assert rc == 0
        assert "KDUMP_DEFAULTS_CHANGED=\n" in out
        assert conf.with_suffix(".bak").read_text() == backup == PACKAGED_DEFAULTS

    def test_runs_the_same_when_wrapped_in_sudo(self, shell, tmp_path):
        conf = tmp_path / "kdump-tools"
        conf.write_text(PACKAGED_DEFAULTS)
        plain = tmp_path / "plain"
        plain.mkdir()
        shutil.copy(conf, plain / "kdump-tools")

        assert run_script(shell, kdump.defaults_command(str(conf), "/data/crash"))[0] == 0
        assert run_script("/bin/bash", wrapped_in_sudo(kdump.defaults_command(str(plain / "kdump-tools"), "/data/crash")))[0] == 0

        assert conf.read_text() == (plain / "kdump-tools").read_text()


@pytest.mark.parametrize("shell", SHELLS)
class TestGrubScript:
    def run(self, shell, tmp_path, dropin_text, **tools):
        grubdir = tmp_path / "grub.d"
        grubdir.mkdir(exist_ok=True)
        dropin = grubdir / "kdump-tools.cfg"
        dropin.write_text(dropin_text)
        (tmp_path / "grub.cfg").write_text("menuentry Ubuntu {\n\tlinux\t/boot/vmlinuz-5.15 root=UUID=x ro\n}\n")
        env = env_with_fake_tools(tmp_path, **tools)
        command = kdump.grub_command("2G", str(dropin), str(tmp_path / "grub.cfg"))
        out = run_script(shell, command, env)
        return out, dropin, (tmp_path / "grub.cfg").read_text()

    def test_stock_range_syntax_is_replaced_by_the_tier_value(self, shell, tmp_path):
        (rc, out, _), dropin, grub_cfg = self.run(shell, tmp_path, STOCK_DROPIN_2204,
                                                  **{"update-grub": FAKE_UPDATE_GRUB})

        assert rc == 0 and "KDUMP_GRUB_OK" in out
        assert dropin.read_text() == 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=2G"\n'
        assert dropin.with_suffix(".cfg.bak").read_text() == STOCK_DROPIN_2204
        assert "KDUMP_GRUB_TOKENS=crashkernel=2G \n" in out
        assert "crashkernel=2G " in grub_cfg

    def test_old_range_syntax_and_extra_arguments(self, shell, tmp_path):
        _, dropin, _ = self.run(shell, tmp_path,
                                STOCK_DROPIN_2004.replace("crashkernel=512M-:192M", "crashkernel=512M-:192M quiet"), **{"update-grub": FAKE_UPDATE_GRUB})
        assert dropin.read_text() == 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT quiet crashkernel=2G"\n'

    def test_file_without_the_line_gets_one_appended(self, shell, tmp_path):
        (rc, out, _), dropin, _ = self.run(shell, tmp_path, "# custom\nGRUB_TIMEOUT=5\n", **{"update-grub": FAKE_UPDATE_GRUB})

        assert rc == 0
        assert dropin.read_text() == ('# custom\nGRUB_TIMEOUT=5\n'
                                      'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT crashkernel=2G"\n')

    def test_second_run_does_not_run_update_grub_again(self, shell, tmp_path):
        counter = tmp_path / "runs"
        tools = {"update-grub": FAKE_UPDATE_GRUB + 'echo run >> "%s"\n' % counter}

        (rc, out, _), _, _ = self.run(shell, tmp_path, STOCK_DROPIN_2204, **tools)
        assert (rc, "KDUMP_GRUB_CHANGED=yes" in out) == (0, True)
        assert counter.read_text().count("run") == 1

        dropin = tmp_path / "grub.d" / "kdump-tools.cfg"
        rc, out, _ = run_script(shell, kdump.grub_command("2G", str(dropin), str(tmp_path / "grub.cfg")),
                                env_with_fake_tools(tmp_path, **tools))

        assert (rc, "KDUMP_GRUB_CHANGED=no" in out) == (0, True)
        assert counter.read_text().count("run") == 1

    def test_node_without_grub_cfg(self, shell, tmp_path):
        grubdir = tmp_path / "grub.d"
        grubdir.mkdir()
        dropin = grubdir / "kdump-tools.cfg"
        dropin.write_text(STOCK_DROPIN_2204)
        rc, out, _ = run_script(shell, kdump.grub_command("2G", str(dropin), str(tmp_path / "missing.cfg")))

        assert (rc, "KDUMP_GRUB=NO_GRUB_CFG" in out) == (0, True)
        assert dropin.read_text() == STOCK_DROPIN_2204

    def test_update_grub_failure_is_reported(self, shell, tmp_path):
        (rc, out, _), _, _ = self.run(shell, tmp_path, STOCK_DROPIN_2204,
                                      **{"update-grub": "echo 'grub-mkconfig: error' >&2\nexit 1\n"})
        assert rc == 1
        assert "KDUMP_GRUB=FAIL update-grub rc=1" in out

    def test_runs_the_same_when_wrapped_in_sudo(self, shell, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        for directory in (tmp_path, plain):
            (directory / "grub.d").mkdir(exist_ok=True)
            (directory / "grub.d" / "kdump-tools.cfg").write_text(STOCK_DROPIN_2204)
            (directory / "grub.cfg").write_text("linux /boot/vmlinuz-5.15 root=UUID=x ro\n")
        tools = {"update-grub": FAKE_UPDATE_GRUB}

        command = kdump.grub_command("2G", str(tmp_path / "grub.d" / "kdump-tools.cfg"), str(tmp_path / "grub.cfg"))
        assert run_script(shell, command, env_with_fake_tools(tmp_path, **tools))[0] == 0
        plain_command = kdump.grub_command("2G", str(plain / "grub.d" / "kdump-tools.cfg"), str(plain / "grub.cfg"))
        assert run_script("/bin/bash", wrapped_in_sudo(plain_command), env_with_fake_tools(plain, **tools))[0] == 0

        assert (tmp_path / "grub.d" / "kdump-tools.cfg").read_text() == (plain / "grub.d" / "kdump-tools.cfg").read_text()
        assert (tmp_path / "grub.cfg").read_text() == (plain / "grub.cfg").read_text()


@pytest.mark.parametrize("shell", SHELLS)
class TestCrashdirScript:
    def test_new_directory_is_world_writable_and_existing_one_keeps_its_mode(self, shell, tmp_path):
        env = env_with_fake_tools(tmp_path, systemctl="exit 0\n")
        new_dir = tmp_path / "crash"
        rc, out, _ = run_script(shell, kdump.crashdir_command(str(new_dir)), env)
        assert (rc, "KDUMP_DIR_OK" in out) == (0, True)
        assert oct(new_dir.stat().st_mode & 0o7777) == "0o1777"

        existing = tmp_path / "existing"
        existing.mkdir()
        existing.chmod(0o700)
        rc, out, _ = run_script(shell, kdump.crashdir_command(str(existing)), env)
        assert (rc, oct(existing.stat().st_mode & 0o777)) == (0, "0o700")

    def test_enabling_the_service_can_fail(self, shell, tmp_path):
        env = env_with_fake_tools(tmp_path, systemctl="echo 'Failed to enable unit' >&2\nexit 1\n")
        rc, out, _ = run_script(shell, kdump.crashdir_command(str(tmp_path / "crash")), env)
        assert (rc, "KDUMP_DIR=FAIL enable" in out) == (1, True)


# ---------------------------------------------------------------------------
# 登记：新步骤必须出现在各个地方
# ---------------------------------------------------------------------------
class TestRegistration:
    def test_registered_right_after_step_19(self):
        order = [cls.step_id for cls in ALL_STEPS]
        assert STEP_MAP["35"] is kdump.KdumpSetup
        assert order[order.index("35") - 1] == "19"

    def test_in_phase_3_and_final_verification(self):
        from src.main import GPUClusterDeploy
        from src.steps.step_final_verification import FinalVerification
        import inspect
        phase_source = inspect.getsource(GPUClusterDeploy.run_phase)
        assert '"18", "19", "35"' in phase_source    # 35 紧跟在 19 之后；2026-12-29 起阶段 3 的末尾还有 12、13
        names = [line for line in inspect.getsource(FinalVerification._check_all_steps).splitlines() if '"35"' in line]
        assert names and "Kdump" in names[0]

    def test_new_cli_category(self):
        from src.deployment.step_adapter import get_step_category
        assert get_step_category("35").value == get_step_category("19").value == "system"


class TestFinalVerification:
    def check(self, waiting):
        class Step:
            def is_configured(self, host):
                return False, "kdump 已配置，重启后才生效"

            def waiting_for_reboot(self, host):
                return waiting

        verifier = FinalVerification(config=Mock(), ssh_manager=Mock(), batch_executor=None, step_registry={"35": Step()})
        return verifier._check_step_config("35", "Kdump", [HOST])

    def test_configured_but_waiting_for_reboot_is_a_warning_not_a_failure(self):
        item = self.check(waiting=True)
        assert (item.status, item.message) == (CheckStatus.WARNING, "已配置，等待重启后生效")
        assert item.details == {HOST: "kdump 已配置，重启后才生效"}

    def test_really_not_configured_is_a_failure(self):
        item = self.check(waiting=False)
        assert (item.status, item.message) == (CheckStatus.FAIL, "未配置")
