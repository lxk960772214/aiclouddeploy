"""
步骤 06（挂载数据盘）的测试（离线）

用假节点按命令内容给出应答，检查 RAID0 / RAID5 创建时发出的命令、
is_configured 对各级别的判定、后置检查，以及级别按整行精确比较
（Raid Level 一行里 raid1 是 raid10 的一部分，不能按子串比较）。
清盘之前的"成员盘能否被独占打开"预检：被占用时一块盘都不动，并说明占用来源。
mdadm --detail 的样本按 mdadm 4.2（Ubuntu 22.04）的输出格式手写。
"""

import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from src.models.cluster import ClusterConfig, NodeConfig, StorageConfig
from src.ssh_manager import SSHResult
from src.steps import step_6_disk_mount as disk_mount
from src.steps.base import StepStatus
from tests.test_test_steps import FakeNode

HOST = "10.20.48.3"
UUID = "11111111-2222-3333-4444-555555555555"


def detail(level, devices, state="clean"):
    """mdadm --detail /dev/md0 的输出。State 一行行尾有一个空格，与真实输出一致"""
    rows = "".join(
        f"       {index}     259       {index:>2}        {index}      active sync set-{'AB'[index % 2]}   /dev/nvme{index}n1\n"
        for index in range(devices)
    )
    resync = "    Resync Status : 12% complete\n" if "resyncing" in state else ""
    layout = {"raid0": "-unknown-", "raid5": "left-symmetric"}.get(level, "near=2")
    return f"""/dev/md0:
           Version : 1.2
     Creation Time : Mon Dec 29 10:12:01 2025
        Raid Level : {level}
        Array Size : 7813826048 (7.45 TiB 8.16 TB)
     Used Dev Size : 3906913024 (3.72 TiB 4.09 TB)
      Raid Devices : {devices}
     Total Devices : {devices}
       Persistence : Superblock is persistent

     Intent Bitmap : Internal

       Update Time : Mon Dec 29 10:15:42 2025
             State : {state}
{resync}    Active Devices : {devices}
   Working Devices : {devices}
    Failed Devices : 0
     Spare Devices : 0

            Layout : {layout}
        Chunk Size : 512K

Consistency Policy : bitmap

              Number   Major   Minor   RaidDevice State
{rows}"""


def storage(type_, count=1, format_disk=True):
    """count 块 nvme 组成的指定级别阵列；single 单独构造"""
    if type_ == "single":
        return StorageConfig(type="single", device="/dev/nvme0n1", mount_point="/data", filesystem="xfs",
                             format_disk=format_disk)
    return StorageConfig(type=type_, devices=[f"/dev/nvme{index}n1" for index in range(count)],
                         mount_point="/data", filesystem="xfs", format_disk=format_disk)


def make_step(config, raid_output="", raid_rc=0, extra_rules=(), stderr_rules=()):
    """extra_rules 排在默认规则之前；stderr_rules 是 (命令片段, stderr 文本)，给需要带 stderr 的失败命令用"""
    rules = list(extra_rules) + [
        # is_configured / post_check / _mount_raid 三处都是这条命令
        ("mdadm --detail /dev/md0", raid_output, raid_rc),
        ("echo 'raid_ready'", "raid_ready\n", 0),
        ("blkid /dev/md0 -s TYPE -o value", "xfs\n", 0),
        ("blkid /dev/md0 -s UUID -o value", UUID + "\n", 0),
        ("mount | grep", "", 1),                          # 挂载点还没有挂载
        ("grep -E", f"UUID={UUID} /data xfs defaults,nofail 0 0\n", 0),   # fstab 里的条目
        ("mountpoint -q", "mounted\n", 0),
    ]
    node = FakeNode(rules)
    ssh = Mock()

    def execute_on_host(host, command, **kwargs):
        rc, stdout = node.run(command)
        stderr = next((text for pattern, text in stderr_rules if pattern in command), "")
        return SSHResult(success=rc == 0, exit_code=rc, stdout=stdout, stderr=stderr, host=host, command=command)

    ssh.execute_on_host = execute_on_host
    cluster = ClusterConfig(nodes=[NodeConfig(hostname="gpu03", ip=HOST, username="root", storage=config)])
    step = disk_mount.DiskMount(config=cluster, ssh_manager=ssh, batch_executor=None, logger=Mock())
    step.node = node
    return step


class TestRaidCreate(unittest.TestCase):
    """节点上还没有阵列时，按配置的级别创建"""

    def test_raid0_is_created_with_level_0(self):
        step = make_step(storage("raid0", 2))
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.SUCCESS)
        create = step.node.issued("mdadm --create")[0]
        self.assertIn("--level=0 --raid-devices=2 /dev/nvme0n1 /dev/nvme1n1 --force --run", create)
        self.assertTrue(step.node.issued("update-initramfs -u"))        # 重启后自动装配

    def test_raid5_is_created_with_level_5(self):
        step = make_step(storage("raid5", 3))
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.SUCCESS)
        create = step.node.issued("mdadm --create")[0]
        self.assertIn("--level=5 --raid-devices=3 /dev/nvme0n1 /dev/nvme1n1 /dev/nvme2n1 --force --run", create)

    def test_raid1_and_raid10_are_unchanged(self):
        for type_, level, count in (("raid1", 1, 2), ("raid10", 10, 4)):
            with self.subTest(type_=type_):
                step = make_step(storage(type_, count))
                self.assertEqual(step.execute([HOST]).status, StepStatus.SUCCESS)
                self.assertIn(f"--level={level} --raid-devices={count}", step.node.issued("mdadm --create")[0])

    def test_unknown_type_is_reported(self):
        step = make_step(StorageConfig(type="raidz", devices=["/dev/nvme0n1", "/dev/nvme1n1"]))
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertIn("未知存储类型: raidz", result.errors[0])
        self.assertEqual(step.node.issued("mkfs"), [])
        self.assertEqual(step.node.issued("mdadm --create"), [])


class TestRaidLevelMatchesExactly(unittest.TestCase):
    """节点上的 RAID10 不能被当成配置里的 RAID1（级别按整行精确比较）"""

    def test_node_raid10_is_not_configured_raid1(self):
        """节点上是 4 块盘的 RAID10，配置改成同样 4 块盘的 RAID1：不算已配置"""
        step = make_step(storage("raid1", 4), detail("raid10", 4))

        configured, reason = step.is_configured(HOST)

        self.assertFalse(configured)
        self.assertIn("RAID级别不匹配 (期望: raid1)", reason)

    def test_node_raid10_is_not_reused_for_raid1(self):
        """同上；format_disk=false 时拒绝重建，也不动盘上的任何东西"""
        step = make_step(storage("raid1", 4, format_disk=False), detail("raid10", 4))
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertIn("与配置不匹配", result.errors[0])
        for destructive in ("mdadm --create", "mdadm --stop", "wipefs", "dd if=", "mkfs"):
            self.assertEqual(step.node.issued(destructive), [], destructive)

    def test_matching_level_is_reused_when_not_formatting(self):
        step = make_step(storage("raid10", 4, format_disk=False), detail("raid10", 4))
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.SUCCESS)
        self.assertEqual(step.node.issued("mdadm --create"), [])
        self.assertEqual(step.node.issued("mkfs"), [])
        self.assertEqual(step.node.issued("mount -a"), ["mount -a"])


class TestIsConfigured(unittest.TestCase):
    def test_raid0_with_matching_array(self):
        step = make_step(storage("raid0", 2), detail("raid0", 2))
        self.assertEqual(step.is_configured(HOST), (True, "/data 已正确挂载"))

    def test_raid5_still_resyncing_counts_as_configured(self):
        """刚建好的 RAID5 在后台同步，不需要再重建一次"""
        step = make_step(storage("raid5", 3), detail("raid5", 3, "active, resyncing"))
        self.assertEqual(step.is_configured(HOST), (True, "/data 已正确挂载"))

    def test_raid5_with_wrong_member_count(self):
        step = make_step(storage("raid5", 3), detail("raid5", 4))
        configured, reason = step.is_configured(HOST)
        self.assertFalse(configured)
        self.assertEqual(reason, "RAID成员数量不匹配 (期望: 3, 实际: 4)")

    def test_degraded_raid5_is_not_configured(self):
        step = make_step(storage("raid5", 3), detail("raid5", 3, "clean, degraded"))
        configured, reason = step.is_configured(HOST)
        self.assertFalse(configured)
        self.assertEqual(reason, "RAID状态异常")

    def test_without_mount_entry(self):
        step = make_step(storage("raid0", 2), detail("raid0", 2))
        # 假节点按顺序取第一条命中的规则：排在最前面的这条覆盖默认的"已挂载"
        step.node.rules.insert(0, ("mountpoint -q", "not_mounted\n", 0))
        configured, reason = step.is_configured(HOST)
        self.assertFalse(configured)
        self.assertEqual(reason, "/data 未挂载")


class TestPostCheck(unittest.TestCase):
    def test_raid_detail_is_read_for_raid_levels(self):
        for type_, level, count in (("raid0", "raid0", 2), ("raid5", "raid5", 3), ("raid1", "raid1", 2)):
            with self.subTest(type_=type_):
                step = make_step(storage(type_, count), detail(level, count))
                self.assertTrue(step.post_check([HOST]))
                self.assertTrue(step.node.issued("mdadm --detail /dev/md0"))

    def test_single_disk_does_not_query_raid(self):
        step = make_step(storage("single"))
        self.assertTrue(step.post_check([HOST]))
        self.assertEqual(step.node.issued("mdadm"), [])


class TestRaidField(unittest.TestCase):
    def test_fields_are_read_from_their_own_lines(self):
        output = detail("raid10", 4)
        self.assertEqual(disk_mount._raid_field(output, "Raid Level"), "raid10")
        self.assertEqual(disk_mount._raid_field(output, "Raid Devices"), "4")
        self.assertEqual(disk_mount._raid_field(output, "Total Devices"), "4")
        # 末尾设备表里有一列叫 State（没有冒号），不能被当成阵列状态
        self.assertEqual(disk_mount._raid_field(output, "State"), "clean")

    def test_raid1_and_raid10_are_told_apart(self):
        self.assertEqual(disk_mount._raid_field(detail("raid10", 4), "Raid Level"), "raid10")
        self.assertEqual(disk_mount._raid_field(detail("raid1", 4), "Raid Level"), "raid1")

    def test_missing_field(self):
        self.assertIsNone(disk_mount._raid_field("", "Raid Level"))
        self.assertIsNone(disk_mount._raid_field("mdadm: cannot open /dev/md0: No such device", "State"))


PROBE = "os.O_RDWR | os.O_EXCL"            # 独占打开预检命令的特征
DESTRUCTIVE = ("mdadm --stop", "mdadm --zero-superblock", "wipefs", "dd if=", "sfdisk --delete",
               "mdadm --create", "mkfs")


class TestMkfsCommand(unittest.TestCase):
    """强制覆盖的开关因文件系统而异：mkfs.ext4 是 -F，mkfs.xfs 是 -f"""

    def test_raid_with_xfs_uses_lowercase_f(self):
        """回归点：2026-12-29，xfs 的阵列被写成 `mkfs.xfs -F`，节点报 invalid option -- 'F'"""
        step = make_step(storage("raid0", 2))
        step.execute([HOST])
        self.assertEqual(step.node.issued("mkfs."), ["mkfs.xfs -f /dev/md0"])

    def test_raid_with_ext4_uses_uppercase_f(self):
        config = StorageConfig(type="raid5", devices=["/dev/nvme0n1", "/dev/nvme1n1", "/dev/nvme2n1"],
                               mount_point="/data", filesystem="ext4", format_disk=True)
        step = make_step(config)
        step.execute([HOST])
        self.assertEqual(step.node.issued("mkfs."), ["mkfs.ext4 -F /dev/md0"])

    def test_single_disk_paths_use_the_same_command(self):
        for filesystem, flag in (("xfs", "-f"), ("ext4", "-F")):
            with self.subTest(filesystem=filesystem):
                config = StorageConfig(type="single", device="/dev/nvme0n1", mount_point="/data",
                                       filesystem=filesystem, format_disk=True)
                step = make_step(config)
                result = step.execute([HOST])

                self.assertEqual(result.status, StepStatus.SUCCESS)
                self.assertEqual(step.node.issued("mkfs."), [f"mkfs.{filesystem} {flag} /dev/nvme0n1"])

    def test_command_helper(self):
        self.assertEqual(disk_mount._mkfs_command("xfs", "/dev/md0"), "mkfs.xfs -f /dev/md0")
        self.assertEqual(disk_mount._mkfs_command("ext4", "/dev/md0"), "mkfs.ext4 -F /dev/md0")


class TestClaimCheck(unittest.TestCase):
    """清盘之前逐块确认成员盘能被独占打开（mdadm --create 打开成员盘的方式）"""

    def test_claimable_members_are_probed_before_wipe(self):
        step = make_step(storage("raid5", 3))
        self.assertEqual(step.execute([HOST]).status, StepStatus.SUCCESS)

        commands = step.node.commands
        first_probe = next(i for i, c in enumerate(commands) if PROBE in c)
        first_wipe = next(i for i, c in enumerate(commands) if "mdadm --zero-superblock" in c)
        self.assertEqual(sum(1 for c in commands if PROBE in c), 3)
        self.assertLess(first_probe, first_wipe)

    def test_unclaimable_member_stops_before_any_destructive_command(self):
        """nvme1n1 被占用（如惰性卸载后仍被 nfsd 持有）：一块盘都不动，错误里说明原因和排查方向。

        回归点：2026-12-29，预检加入之前 nvme0n1 已被清空，才发现 nvme1n1 用不了
        """
        step = make_step(storage("raid0", 2), extra_rules=[("' /dev/nvme1n1", "", 16)])
        result = step.execute([HOST])

        self.assertEqual(result.status, StepStatus.FAILED)
        self.assertIn("/dev/nvme1n1 无法独占打开", result.errors[0])
        self.assertIn("没有改动任何成员盘", result.errors[0])
        self.assertIn("umount -l", result.errors[0])            # 查不到占用者时说明惰性卸载
        self.assertIn("nfs-server", result.errors[0])
        self.assertEqual(sum(1 for c in step.node.commands if PROBE in c), 2)   # 两块盘都探测过了
        for pattern in DESTRUCTIVE:
            self.assertEqual(step.node.issued(pattern), [], pattern)

    def test_visible_holders_are_listed(self):
        """内核持有者、任意命名空间里的挂载点、交换分区、NFS 导出，查到的都写进错误"""
        step = make_step(storage("raid0", 2), extra_rules=[
            ("' /dev/nvme1n1", "", 16),
            ("/sys/block/nvme1n1/holders/", "md127\ndm-3\n", 0),
            ("lsblk -dn -o MAJ:MIN /dev/nvme1n1", "259:0\n", 0),
            ("/mountinfo", "/data1\n", 0),
            ("grep '^/dev/nvme1n1' /proc/swaps", "/dev/nvme1n1\n", 0),
            ("/proc/fs/nfs/exports", "/data1\n", 0),
        ])
        error = step.execute([HOST]).errors[0]

        self.assertIn("内核持有者 md127, dm-3", error)
        self.assertIn("挂载点（含其它挂载命名空间）/data1", error)
        self.assertIn("交换分区 /dev/nvme1n1", error)
        self.assertIn("本机 NFS 导出 /data1", error)
        self.assertNotIn("umount -l", error)                   # 查得到占用者时不再讲惰性卸载

    def test_probe_that_cannot_run_does_not_block(self):
        """节点上没有 python3 等原因导致预检跑不了：告警后照常执行，由 mdadm --create 自己报错"""
        step = make_step(storage("raid0", 2), extra_rules=[(PROBE, "", 127)])
        self.assertEqual(step.execute([HOST]).status, StepStatus.SUCCESS)
        self.assertEqual(len(step.node.issued("mdadm --create")), 1)
        self.assertTrue(step.logger.warning.called)


class TestCreateFailure(unittest.TestCase):
    def test_busy_member_is_explained(self):
        step = make_step(storage("raid0", 2), extra_rules=[("mdadm --create", "", 1)], stderr_rules=[
            ("mdadm --create",
             "mdadm: super1.x cannot open /dev/nvme1n1: Device or resource busy\nmdadm: create aborted\n"),
        ])
        error = step.execute([HOST]).errors[0]

        self.assertIn("RAID创建失败: mdadm: super1.x cannot open /dev/nvme1n1: Device or resource busy; mdadm: create aborted", error)
        self.assertIn("umount -l", error)

    def test_failure_without_busy_keeps_plain_reason(self):
        step = make_step(storage("raid0", 2), extra_rules=[("mdadm --create", "", 1)],
                         stderr_rules=[("mdadm --create", "mdadm: cannot open device\n")])
        self.assertEqual(step.execute([HOST]).errors[0], f"{HOST}: RAID创建失败: mdadm: cannot open device")


class TestClaimProbeCommand(unittest.TestCase):
    """探测命令原样在本机执行一遍：引号写错时假节点应答得再对，到节点上也会失败"""

    def run_probe(self, escaped: bool, path: str) -> int:
        command = disk_mount.DiskMount._CLAIM_PROBE.format(device=path)
        if escaped:
            # 与 SSHConnection.execute 的 sudo 包装相同的转义
            command = 'sh -c "' + command.replace('\\', '\\\\').replace('"', '\\"').replace('$', '\\$') + '"'
        return subprocess.run(["sh", "-c", command], capture_output=True, text=True).returncode

    def test_opens_a_file_and_writes_nothing(self):
        with tempfile.NamedTemporaryFile() as handle:
            handle.write(b"unchanged")
            handle.flush()
            for escaped in (False, True):
                with self.subTest(escaped=escaped):
                    self.assertEqual(self.run_probe(escaped, handle.name), 0)
                    with open(handle.name, "rb") as check:
                        self.assertEqual(check.read(), b"unchanged")

    def test_other_errors_exit_17(self):
        for escaped in (False, True):
            with self.subTest(escaped=escaped):
                self.assertEqual(self.run_probe(escaped, "/nonexistent/device"), 17)


if __name__ == "__main__":
    unittest.main()
