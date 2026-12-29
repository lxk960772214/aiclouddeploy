"""
步骤06: 挂载数据盘
"""

from typing import List, Dict, Any, Optional
from src.steps.base import BaseStep, StepResult, StepStatus
from src.models.cluster import StorageConfig, StorageType


def _raid_field(raid_output: str, field: str) -> Optional[str]:
    """从 mdadm --detail 的输出里取一个字段的值（如 "Raid Level"、"State"），没有这一行返回 None。

    字段按整行精确匹配，不能用子串："Raid Level : raid1" 是 "Raid Level : raid10"
    的一部分，用 in 判断会把节点上的 RAID10 当成配置里的 RAID1。
    """
    for line in raid_output.split("\n"):
        if line.strip().startswith(field + " :"):
            return line.split(":", 1)[1].strip()
    return None


def _mkfs_command(filesystem: str, device: str) -> str:
    """格式化命令。强制覆盖的开关因文件系统而异（StorageConfig.MKFS_FORCE_FLAGS）：
    mkfs.ext4 是 -F，mkfs.xfs 是 -f。曾经两处都写死成 `-F`，配 xfs 时在节点上报
    invalid option -- 'F'（2026-12-29）"""
    return f"mkfs.{filesystem} {StorageConfig.MKFS_FORCE_FLAGS[filesystem]} {device}"


class DiskMount(BaseStep):
    """挂载数据盘"""

    step_id = "06"
    step_name = "挂载数据盘"
    step_description = "格式化并挂载数据盘（支持单盘和RAID）"
    requires_sudo = True
    supports_batch = False  # 每个节点配置可能不同，不支持批量
    timeout = 900  # RAID10 初始化需要更长时间

    def _get_node_storage(self, hostname: str) -> Optional[StorageConfig]:
        """获取节点存储配置"""
        for node in self.config.nodes:
            if node.hostname == hostname:
                return node.storage
        return None

    # ── 单盘挂载 ──────────────────────────────────────────

    def _mount_single_disk(self, host: str, device: str, mount_point: str,
                           filesystem: str = "ext4", format_disk: bool = True) -> Dict[str, Any]:
        """单盘挂载"""
        results = {}
        results["format_disk"] = format_disk

        # 1. 检查设备是否存在
        check_cmd = f"ls -la {device}"
        check_result = self.execute_on_host(host, check_cmd)
        if not check_result["success"]:
            return {"success": False, "error": f"设备 {device} 不存在"}

        # 2. 卸载现有挂载（该设备上的任何分区）
        self._unmount_device_partitions(host, device)

        # 3. 获取设备信息（检查是否已格式化 + 实际文件系统类型）
        blkid_cmd = f"blkid {device}"
        blkid_result = self.execute_on_host(host, blkid_cmd, sudo=True)
        is_formatted = blkid_result["success"]
        results["already_formatted"] = is_formatted

        actual_fs = self._detect_filesystem_type(host, device)
        results["actual_filesystem"] = actual_fs
        results["filesystem"] = filesystem

        # 4. 格式化或类型校验
        if format_disk:
            # format_disk=true：无条件按配置的 filesystem 重新格式化
            # （即便设备已格式化也重新格式化，确保类型与配置一致）
            self.logger.info(f"[{host}] 格式化设备 {device} 为 {filesystem}（format_disk=true）")
            format_cmd = _mkfs_command(filesystem, device)
            format_result = self.execute_on_host(host, format_cmd, sudo=True)
            results["format"] = format_result
            if not format_result["success"]:
                return {"success": False, "error": f"格式化设备 {device} 失败", "results": results}
            fstab_fs = filesystem
        else:
            # format_disk=false：不格式化，但必须校验实际类型与配置一致，
            # 不一致则报错跳过挂载，避免悄悄按实际类型挂载造成隐藏错误。
            if not is_formatted:
                return {
                    "success": False,
                    "error": f"设备 {device} 未格式化且 format_disk=false，拒绝挂载（请设置 format_disk=true 或先手动格式化为 {filesystem}）",
                    "results": results,
                }
            if actual_fs != filesystem:
                return {
                    "success": False,
                    "error": f"设备 {device} 实际文件系统为 '{actual_fs}'，与配置 filesystem='{filesystem}' 不符（format_disk=false），拒绝挂载以避免隐藏错误",
                    "results": results,
                }
            results["format"] = {"success": True, "message": "format_disk=false，类型匹配，跳过格式化"}
            fstab_fs = filesystem  # 与 actual_fs 一致

        # 5. 获取UUID（格式化后或已有）
        uuid_cmd = f"blkid {device} -s UUID -o value"
        uuid_result = self.execute_on_host(host, uuid_cmd, sudo=True)
        if not uuid_result["success"]:
            return {"success": False, "error": "获取UUID失败", "results": results}
        uuid = uuid_result["stdout"].strip()
        results["uuid"] = uuid

        # 6. 创建挂载点
        mkdir_cmd = f"mkdir -p {mount_point}"
        mkdir_result = self.execute_on_host(host, mkdir_cmd, sudo=True)
        results["mkdir"] = mkdir_result

        # 7. 检查现有挂载
        check_mount_cmd = f"mount | grep '{mount_point}'"
        check_mount_result = self.execute_on_host(host, check_mount_cmd)
        is_mounted = check_mount_result["success"]
        results["already_mounted"] = is_mounted

        if is_mounted:
            self.logger.info(f"[{host}] {mount_point} 已挂载，先卸载")
            umount_cmd = f"umount {mount_point}"
            self.execute_on_host(host, umount_cmd, sudo=True)

        # 8. 添加到fstab（类型已校验/已格式化为配置值，直接使用配置 filesystem）
        fstab_uuid = self._build_fstab_uuid(uuid, device)
        fstab_entry = f"{fstab_uuid} {mount_point} {fstab_fs} defaults,nofail 0 0"

        # 移除现有同挂载点条目
        self._remove_fstab_entry(host, mount_point)

        # 添加新条目
        add_fstab_cmd = f"echo '{fstab_entry}' >> /etc/fstab"
        add_result = self.execute_on_host(host, add_fstab_cmd, sudo=True)
        results["fstab"] = add_result

        # 9. 挂载
        mount_cmd = "mount -a"
        mount_result = self.execute_on_host(host, mount_cmd, sudo=True)
        results["mount"] = mount_result

        # 10. 验证
        verify_cmd = f"df -h {mount_point}"
        verify_result = self.execute_on_host(host, verify_cmd)
        results["verify"] = verify_result

        return {
            "success": verify_result["success"],
            "results": results
        }

    # ── RAID 挂载 ──────────────────────────────────────────

    def _unmount_device_partitions(self, host: str, device: str) -> None:
        """卸载指定设备上所有分区的现有挂载，并清理 fstab"""
        # 获取设备上所有分区（如 /dev/nvme0n1 → nvme0n1p1, nvme0n1p2 等）
        device_name = device.replace("/dev/", "")
        ls_partitions_cmd = f"lsblk -ln -o NAME,MOUNTPOINT {device} 2>/dev/null"
        result = self.execute_on_host(host, ls_partitions_cmd, sudo=True)

        if not result["success"]:
            return

        mounts_to_remove = []
        for line in result.get("stdout", "").strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] and parts[1] != "/":
                # 分区有挂载点
                partition_name = parts[0]
                mount_point = parts[1]
                mounts_to_remove.append((partition_name, mount_point))

        for partition_name, mount_point in mounts_to_remove:
            self.logger.info(f"[{host}] 卸载分区 {partition_name} (挂载点: {mount_point})")
            # 卸载
            umount_cmd = f"umount {mount_point}"
            self.execute_on_host(host, umount_cmd, sudo=True)
            # 清理 fstab 中该挂载点的条目
            self._remove_fstab_entry(host, mount_point)

    def _release_lvm_on_device(self, host: str, device: str) -> None:
        """释放成员设备上的 LVM 占用（卸载 LV、停用 VG、移除残留 dm 设备）

        mdadm --create 对仍被 dm 设备（LVM 逻辑卷）持有的盘报
        "Device or resource busy"。PV 元数据完好时 vgchange -an 即可；
        若 PV 头已被 wipefs 清掉（先清盘后才发现 LVM 的情况），pvs/vgchange
        都看不到该 VG，只能对 lsblk 显示的 dm 子设备逐个 dmsetup remove。
        """
        lsblk_cmd = f"lsblk -ln -o NAME,TYPE,MOUNTPOINT {device} 2>/dev/null"
        result = self.execute_on_host(host, lsblk_cmd, sudo=True)
        if not result["success"]:
            return

        dm_names = []
        for line in result.get("stdout", "").strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split()
            if len(parts) >= 2 and "lvm" in parts[1]:
                dm_names.append(parts[0])
                # 逻辑卷若已挂载，先卸载并清理 fstab（否则 vgchange -an 失败，
                # 残留条目还会让后续 mount -a 报错）
                if len(parts) >= 3 and parts[2] != "/":
                    self.logger.info(f"[{host}] 卸载逻辑卷 {parts[0]} ({parts[2]})")
                    self.execute_on_host(host, f"umount {parts[2]} 2>/dev/null || true", sudo=True)
                    self._remove_fstab_entry(host, parts[2])

        if not dm_names:
            return

        # 1. 规范路径：PV 元数据完好时，按 VG 停用（会停用该 VG 下全部 LV）
        for dm_name in dm_names:
            vg_cmd = f"dmsetup splitname {dm_name} --noheadings 2>/dev/null | cut -d: -f1"
            vg_result = self.execute_on_host(host, vg_cmd, sudo=True)
            vg = vg_result.get("stdout", "").strip()
            if vg:
                self.logger.info(f"[{host}] 停用 LVM 卷组 {vg}")
                self.execute_on_host(host, f"vgchange -an {vg} 2>/dev/null || true", sudo=True)

        # 2. 兜底：PV 头已丢失（pvs 看不到、vgchange 无效）时强制移除残留 dm
        result = self.execute_on_host(host, lsblk_cmd, sudo=True)
        for line in result.get("stdout", "").strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2 and "lvm" in parts[1]:
                self.logger.info(f"[{host}] 移除残留 dm 设备 {parts[0]}（PV 元数据已丢失）")
                self.execute_on_host(host, f"dmsetup remove -f /dev/mapper/{parts[0]} 2>/dev/null || true", sudo=True)

    def _wipe_devices(self, host: str, devices: List[str]) -> None:
        """彻底清除设备上的分区表、文件系统签名和 RAID 超级块"""
        for dev in devices:
            self.logger.info(f"[{host}] 清除设备 {dev} 的分区表和签名")

            # 1. 停止该设备上的 RAID 成员（如有）
            zero_superblock_cmd = f"mdadm --zero-superblock {dev} 2>/dev/null || true"
            self.execute_on_host(host, zero_superblock_cmd, sudo=True)
            # 也对分区清除超级块
            zero_part_cmd = f"mdadm --zero-superblock {dev}* 2>/dev/null || true"
            self.execute_on_host(host, zero_part_cmd, sudo=True)

            # 2. 清除所有子分区 + 盘本身的文件系统/PV 签名。
            # 必须覆盖全部分区：dd 只清盘头 10MB，深处分区的 LVM PV 头
            # 清不到；签名一旦残留，清盘过程中的 udev 事件会触发 LVM
            # 自动激活（pvscan --cache -aay）把 VG 重新拉起占住磁盘
            wipe_children_cmd = f"wipefs -a {dev}* 2>/dev/null || true"
            self.execute_on_host(host, wipe_children_cmd, sudo=True)

            # 3. 删除所有分区
            # sfdisk 方式删除所有分区
            delete_parts_cmd = f"sfdisk --delete {dev} 2>/dev/null || true"
            self.execute_on_host(host, delete_parts_cmd, sudo=True)
            # partx 强制让内核丢弃分区表项（partprobe 对仍被占用的分区不生效）
            partx_cmd = f"partx -d {dev} 2>/dev/null || true"
            self.execute_on_host(host, partx_cmd, sudo=True)

            # 4. 用 dd 清零分区表头部（确保干净）
            dd_cmd = f"dd if=/dev/zero of={dev} bs=1M count=10 2>/dev/null || true"
            self.execute_on_host(host, dd_cmd, sudo=True)

            # 5. 再次 wipefs（清除 dd 后可能残留的签名）
            wipefs_cmd2 = f"wipefs -a {dev} 2>/dev/null || true"
            self.execute_on_host(host, wipefs_cmd2, sudo=True)

            # 6. 让内核重新读取分区表
            partprobe_cmd = f"partprobe {dev} 2>/dev/null || true"
            self.execute_on_host(host, partprobe_cmd, sudo=True)

    def _ensure_device_released(self, host: str, device: str, max_retries: int = 3) -> bool:
        """确认设备已无任何子设备/占用，mdadm --create 的前置守卫。

        清盘过程中 wipefs/dd 的 udev 事件可能触发 LVM 自动激活
        （pvscan --cache -aay）：只要某个分区的 PV 签名还没被清掉，
        VG 就会被重新拉起并占住磁盘（mdadm 报 Device or resource busy）。
        所以必须以"验证-重试"收尾：发现残留子设备就再次
        释放 + 清签名 + 删内核分区表；签名清干净后自动激活失去燃料，
        循环必然收敛。
        """
        import time
        lsblk_cmd = f"lsblk -ln -o NAME,TYPE,MOUNTPOINT {device} 2>/dev/null"
        dev_name = device.replace("/dev/", "")

        for attempt in range(1, max_retries + 1):
            result = self.execute_on_host(host, lsblk_cmd, sudo=True)
            children = []
            for line in result.get("stdout", "").strip().split("\n"):
                parts = line.split()
                if len(parts) >= 2 and parts[0] != dev_name:
                    children.append(parts[0])
            if not children:
                return True

            self.logger.warning(
                f"[{host}] {device} 仍有子设备 {children}（第{attempt}次清理，"
                f"疑似 wipe 触发 LVM 自动激活），重新释放"
            )
            self._unmount_device_partitions(host, device)
            self._release_lvm_on_device(host, device)

            # swap 分区占用（lsblk 的 TYPE 列不含 swap，从 /proc/swaps 找）
            swap_result = self.execute_on_host(host, "cat /proc/swaps", sudo=True)
            for line in swap_result.get("stdout", "").split("\n")[1:]:
                fields = line.split()
                if fields and fields[0].startswith(device):
                    self.logger.info(f"[{host}] 关闭交换分区 {fields[0]}")
                    self.execute_on_host(host, f"swapoff {fields[0]} 2>/dev/null || true", sudo=True)

            # 清掉所有子设备的签名（深处分区的 PV 头也在这里清）
            self.execute_on_host(host, f"wipefs -a {device}* 2>/dev/null || true", sudo=True)
            # 强制内核丢弃分区表项
            self.execute_on_host(host, f"partx -d {device} 2>/dev/null || true", sudo=True)
            self.execute_on_host(host, f"partprobe {device} 2>/dev/null || true", sudo=True)
            time.sleep(2)

        result = self.execute_on_host(host, lsblk_cmd, sudo=True)
        for line in result.get("stdout", "").strip().split("\n"):
            parts = line.split()
            if len(parts) >= 2 and parts[0] != dev_name:
                self.logger.error(f"[{host}] {device} 无法释放，仍被占用: {parts[0]}")
                return False
        return True

    # 以独占方式打开盘后立即关闭，不写入任何数据。mdadm --create 就是以这种方式打开
    # 成员盘的，打不开就报 "Device or resource busy"。
    # 退出码：0 可以独占打开；16 被占用（EBUSY）；其它值表示预检本身没能执行
    _CLAIM_PROBE = (
        "python3 -c 'import os, sys\n"
        "try:\n"
        "    os.close(os.open(sys.argv[1], os.O_RDWR | os.O_EXCL))\n"
        "except OSError as e:\n"
        "    sys.exit(16 if e.errno == 16 else 17)' {device}"
    )

    def _check_device_claimable(self, host: str, device: str) -> tuple:
        """mdadm --create 能否打开这块盘（只打开不写入）。返回 (是否可用, 不可用时的说明)。

        预检本身没能执行（如节点上没有 python3）时按可用处理并告警：
        mdadm --create 还会给出它自己的报错。
        """
        result = self.execute_on_host(host, self._CLAIM_PROBE.format(device=device), sudo=True)
        if result["success"]:
            return True, ""
        if result.get("exit_code") != 16:
            stderr = str(result.get("stderr") or "").strip() or "无输出"
            self.logger.warning(f"[{host}] 无法对 {device} 做独占打开预检（退出码 {result.get('exit_code')}）: {stderr}")
            return True, ""
        return False, (
            f"{device} 无法独占打开（Device or resource busy）。mdadm --create 以同样的方式打开成员盘，"
            f"所以在这里中止，没有改动任何成员盘。{self._describe_device_holders(host, device)}"
        )

    def _describe_device_holders(self, host: str, device: str) -> str:
        """能查到的占用来源（只读），以及都查不到时的说明"""
        name = device.replace("/dev/", "")
        found = []

        def lines(cmd: str) -> List[str]:
            output = self.execute_on_host(host, cmd, sudo=True).get("stdout", "")
            return [line.strip() for line in output.split("\n") if line.strip()]

        holders = lines(f"ls /sys/block/{name}/holders/ 2>/dev/null")
        if holders:
            found.append(f"内核持有者 {', '.join(holders)}")

        # 设备号（如 259:0）在所有挂载命名空间的挂载表里查找挂载点
        majmin = self.execute_on_host(host, f"lsblk -dn -o MAJ:MIN {device}", sudo=True).get("stdout", "").strip()
        if majmin:
            mounts = lines(f"grep -h ' {majmin} ' /proc/[0-9]*/mountinfo 2>/dev/null | cut -d' ' -f5 | sort -u | head -5")
            if mounts:
                found.append(f"挂载点（含其它挂载命名空间）{', '.join(mounts)}")

        swaps = lines(f"grep '^{device}' /proc/swaps | cut -d' ' -f1")
        if swaps:
            found.append(f"交换分区 {', '.join(swaps)}")

        exports = lines("grep -v '^#' /proc/fs/nfs/exports 2>/dev/null | cut -f1 | sort -u")
        if exports:
            found.append(f"本机 NFS 导出 {', '.join(exports)}")

        if found:
            visible = "能查到的占用：" + "；".join(found) + "。"
        else:
            visible = ("lsblk、/sys/block 的 holders、各挂载命名空间的挂载表和交换分区里都查不到占用。"
                       "这通常是 umount -l（惰性卸载）留下的文件系统引用：挂载点已经从挂载表里消失，"
                       "内核仍然持有这个文件系统，常见来源是目录曾被 NFS 导出。")
        return (
            f"{visible}先解除占用再重新运行（NFS 导出目录被 nfsd 持有时停掉 nfs-server 可以释放，"
            "仍然不行就需要重启节点）。"
        )

    def _describe_create_failure(self, host: str, devices: List[str], create_result: Dict[str, Any]) -> str:
        """mdadm --create 失败的原因；成员盘被占用时附上占用来源"""
        stderr = str(create_result.get("stderr") or "").strip().replace("\n", "; ")
        error = f"RAID创建失败: {stderr}" if stderr else "RAID创建失败"
        busy = [dev for dev in devices if dev in stderr]
        if busy:
            error += " " + self._describe_device_holders(host, busy[0])
        return error

    def _install_mdadm(self, host: str) -> bool:
        """安装 mdadm 工具"""
        check_cmd = "which mdadm 2>/dev/null"
        result = self.execute_on_host(host, check_cmd)
        if result["success"]:
            return True

        self.logger.info(f"[{host}] 安装 mdadm...")
        install_cmd = "apt-get update -qq && apt-get install -y -qq mdadm"
        install_result = self.execute_on_host(host, install_cmd, sudo=True, timeout=300)
        return install_result["success"]

    def _mount_raid(self, host: str, devices: List[str], raid_level: int,
                    mount_point: str, filesystem: str = "ext4", format_disk: bool = True) -> Dict[str, Any]:
        """RAID挂载（完整流程：卸载→清除分区→创建RAID→格式化→挂载）"""
        results = {}
        results["format_disk"] = format_disk
        raid_device = "/dev/md0"

        # 1. 检查所有设备是否存在
        for dev in devices:
            check_cmd = f"ls -la {dev}"
            check_result = self.execute_on_host(host, check_cmd)
            if not check_result["success"]:
                return {"success": False, "error": f"设备 {dev} 不存在"}

        # 2. 安装 mdadm
        if not self._install_mdadm(host):
            return {"success": False, "error": "mdadm 安装失败"}

        # 3. 检查 RAID 是否已存在且正确
        raid_exists = False
        raid_correct = False
        check_raid_cmd = f"mdadm --detail {raid_device} 2>/dev/null || true"
        check_raid_result = self.execute_on_host(host, check_raid_cmd, sudo=True)
        raid_output = check_raid_result.get("stdout", "")

        if "State :" in raid_output:
            raid_exists = True
            # 检查 RAID 是否与配置匹配：级别和成员设备数都要相等
            raid_correct = (
                _raid_field(raid_output, "Raid Level") == f"raid{raid_level}"
                and _raid_field(raid_output, "Raid Devices") == str(len(devices))
            )

        if raid_exists and raid_correct and not format_disk:
            # RAID 已存在且正确，且不需要格式化 → 直接使用
            self.logger.info(f"[{host}] RAID设备 {raid_device} 已存在且配置正确，直接使用")
            results["raid_exists"] = True
            results["raid_correct"] = True
        else:
            # 需要重建 RAID
            if not format_disk:
                # 重建 = 停止旧RAID + wipefs/dd 清盘 + mdadm create，必然清空
                # 成员盘数据。format_disk=false 的语义是"不碰盘上数据"。
                # 单盘路径对"未格式化 + format_disk=false"早已拒绝，RAID 路径
                # 曾漏掉此守卫：RAID 不存在时先清盘、到 mkfs 阶段才校验
                # format_disk，等于数据已经没了才拒绝（2026-09-11 事故）。
                why = "不存在" if not raid_exists else "与配置不匹配"
                return {
                    "success": False,
                    "error": (
                        f"RAID设备 {raid_device} {why}，重建会清空全部成员设备"
                        f"（{', '.join(devices)}）的数据；当前 format_disk=false，拒绝执行。"
                        f"确认成员盘数据可丢弃后，将 format_disk 设为 true 重新运行"
                    ),
                    "results": results,
                }
            if raid_exists:
                self.logger.info(f"[{host}] 停止现有 RAID 设备 {raid_device}")
                stop_cmd = f"mdadm --stop {raid_device} 2>/dev/null || true"
                self.execute_on_host(host, stop_cmd, sudo=True)
                # 等待设备释放
                import time
                time.sleep(2)

            # 卸载和清盘之前，先确认每块成员盘都能被独占打开——mdadm --create 就是这样打开
            # 成员盘的。必须早于任何清盘动作，否则会出现"一块成员盘已经被清空，另一块却
            # 因为被占用而创建失败"（2026-12-29）。它能发现 lsblk 看不到的一类占用：
            # umount -l（惰性卸载）之后仍被内核持有的文件系统
            for dev in devices:
                claimable, reason = self._check_device_claimable(host, dev)
                if not claimable:
                    self.logger.error(f"[{host}] {reason}")
                    return {"success": False, "error": reason, "results": results}

            # 4. 卸载所有成员设备上的现有挂载，并释放 LVM/dm 占用
            self.logger.info(f"[{host}] 卸载成员设备上的现有挂载")
            for dev in devices:
                self._unmount_device_partitions(host, dev)
                self._release_lvm_on_device(host, dev)

            # 5. 清除所有成员设备上的分区表和签名
            self.logger.info(f"[{host}] 清除成员设备上的分区表和签名")
            self._wipe_devices(host, devices)

            # 6. 创建 RAID（先确认成员盘已完全释放——LVM 自动激活可能在
            #    清盘过程中把 VG 重新拉起，必须验证后才交给 mdadm）
            for dev in devices:
                if not self._ensure_device_released(host, dev):
                    return {"success": False, "error": f"成员设备 {dev} 仍被占用（LVM/分区残留），RAID创建中止", "results": results}

            self.logger.info(f"[{host}] 创建 RAID{raid_level}: {', '.join(devices)}")
            devices_str = " ".join(devices)
            create_cmd = (
                f"mdadm --create {raid_device} --level={raid_level} "
                f"--raid-devices={len(devices)} {devices_str} --force --run"
            )
            create_result = self.execute_on_host(host, create_cmd, sudo=True)
            results["create_raid"] = create_result

            if not create_result["success"]:
                return {"success": False, "error": self._describe_create_failure(host, devices, create_result),
                        "results": results}

            # 7. 保存 RAID 配置
            self.logger.info(f"[{host}] 保存 RAID 配置")
            # 先备份再覆盖，避免重复追加
            save_cmd = (
                f"mkdir -p /etc/mdadm && "
                f"cp /etc/mdadm/mdadm.conf /etc/mdadm/mdadm.conf.bak 2>/dev/null || true && "
                f"mdadm --detail --scan > /etc/mdadm/mdadm.conf"
            )
            save_result = self.execute_on_host(host, save_cmd, sudo=True)
            results["save_raid"] = save_result

            # 更新 initramfs，确保重启后 RAID 自动装配
            initramfs_cmd = "update-initramfs -u 2>/dev/null || true"
            self.execute_on_host(host, initramfs_cmd, sudo=True)

        # 8. 等待 RAID 设备就绪
        wait_cmd = f"ls -la {raid_device} && echo 'raid_ready'"
        wait_result = self.execute_on_host(host, wait_cmd, sudo=True)
        if "raid_ready" not in wait_result.get("stdout", ""):
            return {"success": False, "error": f"RAID设备 {raid_device} 未就绪"}

        # 9. 检查 RAID 是否已格式化 + 实际文件系统类型
        blkid_cmd = f"blkid {raid_device}"
        blkid_result = self.execute_on_host(host, blkid_cmd, sudo=True)
        is_formatted = blkid_result["success"]
        results["already_formatted"] = is_formatted

        actual_fs = self._detect_filesystem_type(host, raid_device)
        results["actual_filesystem"] = actual_fs
        results["filesystem"] = filesystem

        # 10. 格式化或类型校验
        if format_disk:
            # format_disk=true：无条件按配置的 filesystem 重新格式化
            self.logger.info(f"[{host}] 格式化RAID设备 {raid_device} 为 {filesystem}（format_disk=true）")
            format_cmd = _mkfs_command(filesystem, raid_device)
            format_result = self.execute_on_host(host, format_cmd, sudo=True, timeout=600)
            results["format"] = format_result
            if not format_result["success"]:
                return {"success": False, "error": f"格式化RAID设备 {raid_device} 失败", "results": results}
            fstab_fs = filesystem
        else:
            # format_disk=false：不格式化，校验实际类型与配置一致，否则报错跳过挂载
            if not is_formatted:
                return {
                    "success": False,
                    "error": f"RAID设备 {raid_device} 未格式化且 format_disk=false，拒绝挂载（请设置 format_disk=true 或先手动格式化为 {filesystem}）",
                    "results": results,
                }
            if actual_fs != filesystem:
                return {
                    "success": False,
                    "error": f"RAID设备 {raid_device} 实际文件系统为 '{actual_fs}'，与配置 filesystem='{filesystem}' 不符（format_disk=false），拒绝挂载以避免隐藏错误",
                    "results": results,
                }
            results["format"] = {"success": True, "message": "format_disk=false，类型匹配，跳过格式化"}
            fstab_fs = filesystem  # 与 actual_fs 一致

        # 11. 获取UUID（格式化后或已有）
        uuid_cmd = f"blkid {raid_device} -s UUID -o value"
        uuid_result = self.execute_on_host(host, uuid_cmd, sudo=True)
        if not uuid_result["success"]:
            return {"success": False, "error": "获取RAID UUID失败", "results": results}
        uuid = uuid_result["stdout"].strip()
        results["uuid"] = uuid

        # 12. 创建挂载点
        mkdir_cmd = f"mkdir -p {mount_point}"
        mkdir_result = self.execute_on_host(host, mkdir_cmd, sudo=True)
        results["mkdir"] = mkdir_result

        # 13. 检查现有挂载
        check_mount_cmd = f"mount | grep '{mount_point}'"
        check_mount_result = self.execute_on_host(host, check_mount_cmd)
        is_mounted = check_mount_result["success"]
        results["already_mounted"] = is_mounted

        if is_mounted:
            self.logger.info(f"[{host}] {mount_point} 已挂载，先卸载")
            umount_cmd = f"umount {mount_point}"
            self.execute_on_host(host, umount_cmd, sudo=True)

        # 14. 添加到fstab（类型已校验/已格式化为配置值，直接使用配置 filesystem）
        fstab_uuid = self._build_fstab_uuid(uuid, raid_device)
        fstab_entry = f"{fstab_uuid} {mount_point} {fstab_fs} defaults,nofail 0 0"

        # 移除现有同挂载点条目
        self._remove_fstab_entry(host, mount_point)

        # 添加新条目
        add_fstab_cmd = f"echo '{fstab_entry}' >> /etc/fstab"
        add_result = self.execute_on_host(host, add_fstab_cmd, sudo=True)
        results["fstab"] = add_result

        # 15. 挂载
        mount_cmd = "mount -a"
        mount_result = self.execute_on_host(host, mount_cmd, sudo=True)
        results["mount"] = mount_result

        # 16. 验证
        verify_cmd = f"df -h {mount_point}"
        verify_result = self.execute_on_host(host, verify_cmd)
        results["verify"] = verify_result

        return {
            "success": verify_result["success"],
            "results": results
        }

    # ── 工具方法 ──────────────────────────────────────────

    def _detect_filesystem_type(self, host: str, device: str) -> Optional[str]:
        """检测设备实际的文件系统类型（blkid TYPE 字段）。检测失败返回 None。"""
        cmd = f"blkid {device} -s TYPE -o value"
        result = self.execute_on_host(host, cmd, sudo=True)
        if result["success"]:
            detected = result.get("stdout", "").strip()
            if detected:
                return detected
        return None

    def _build_fstab_uuid(self, uuid: Optional[str], fallback_device: str) -> str:
        """构建 fstab 的 UUID/设备路径字段"""
        if uuid and uuid != fallback_device and not uuid.startswith('/') and not uuid.startswith('UUID='):
            return f"UUID={uuid}"
        elif uuid and uuid.startswith('UUID='):
            return uuid
        elif uuid and uuid.startswith('/'):
            return uuid  # 设备路径直接使用
        else:
            return fallback_device  # 回退到设备路径

    def _remove_fstab_entry(self, host: str, mount_point: str) -> None:
        """移除 fstab 中指定挂载点的条目"""
        mount_point_escaped = mount_point.replace('/', '\\/')
        check_cmd = f"grep -E '^[^#]*{mount_point_escaped}[[:space:]]' /etc/fstab"
        check_result = self.execute_on_host(host, check_cmd, sudo=True)

        if check_result["success"]:
            self.logger.info(f"[{host}] 移除fstab中 {mount_point} 的现有条目")
            remove_cmd = (
                f"grep -v -E '^[^#]*{mount_point_escaped}[[:space:]]' /etc/fstab > /tmp/fstab.tmp && "
                f"cat /tmp/fstab.tmp > /etc/fstab && rm -f /tmp/fstab.tmp"
            )
            self.execute_on_host(host, remove_cmd, sudo=True)

    def _get_node_config_by_ip(self, host: str):
        """根据 IP 获取节点配置"""
        if not self.config:
            return None
        for node in self.config.nodes:
            if node.ip == host:
                return node
        return None

    # ── 主执行 ──────────────────────────────────────────

    def execute(self, hosts: List[str]) -> StepResult:
        """执行磁盘挂载"""
        all_results = {}
        errors = []

        for host in hosts:
            node = self._get_node_config_by_ip(host)

            if not node or not node.storage:
                self.logger.warning(f"[{host}] 未配置存储，跳过")
                all_results[host] = {"success": True, "skipped": True}
                continue

            storage = node.storage
            self.logger.info(f"[{host}] 配置存储: {storage.type}")

            try:
                filesystem = storage.filesystem if hasattr(storage, 'filesystem') else "ext4"
                format_disk = storage.format_disk if hasattr(storage, 'format_disk') else False

                if storage.type_name == StorageType.SINGLE.value:
                    result = self._mount_single_disk(
                        host,
                        storage.device,
                        storage.mount_point,
                        filesystem,
                        format_disk
                    )
                elif storage.raid_level is not None:
                    result = self._mount_raid(
                        host,
                        storage.devices,
                        storage.raid_level,
                        storage.mount_point,
                        filesystem,
                        format_disk
                    )
                else:
                    result = {"success": False, "error": f"未知存储类型: {storage.type}"}

                all_results[host] = result

                if not result.get("success"):
                    errors.append(f"{host}: {result.get('error', '未知错误')}")

            except Exception as e:
                errors.append(f"{host}: {str(e)}")
                all_results[host] = {"success": False, "error": str(e)}

        success_count = sum(1 for r in all_results.values() if r.get("success"))

        if errors:
            return StepResult(
                step_id=self.step_id,
                step_name=self.step_name,
                status=StepStatus.FAILED if success_count == 0 else StepStatus.SUCCESS,
                message=f"磁盘挂载完成，成功: {success_count}/{len(hosts)}",
                errors=errors,
                host_results=all_results
            )

        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS,
            message=f"磁盘挂载完成，成功: {success_count}/{len(hosts)}",
            host_results=all_results
        )

    # ── 配置检查 ──────────────────────────────────────────

    def is_configured(self, host: str) -> tuple:
        """
        检查数据盘是否已正确配置

        检查项:
        1. 存储配置是否存在
        2. RAID 模式: RAID 设备是否存在且正常
        3. 挂载点是否正确挂载
        4. fstab 条目是否正确

        Returns:
            tuple[bool, str]: (是否已配置, 检查详情)
        """
        node = self._get_node_config_by_ip(host)

        if not node or not node.storage:
            return True, "未配置存储，跳过"

        storage = node.storage
        mount_point = storage.mount_point

        # RAID 模式额外检查
        if storage.raid_level is not None:
            raid_device = "/dev/md0"

            # 检查 RAID 设备是否存在且正常
            raid_cmd = f"mdadm --detail {raid_device} 2>/dev/null || echo 'RAID_NOT_FOUND'"
            raid_result = self.execute_on_host(host, raid_cmd, sudo=True)
            raid_output = raid_result.get("stdout", "")

            if "RAID_NOT_FOUND" in raid_output or "State :" not in raid_output:
                return False, f"RAID设备 {raid_device} 不存在"

            # 检查 RAID 级别是否匹配（整行精确比较，见 _raid_field）
            raid_level_str = f"raid{storage.raid_level}"
            if _raid_field(raid_output, "Raid Level") != raid_level_str:
                return False, f"RAID级别不匹配 (期望: {raid_level_str})"

            # 检查 RAID 状态（clean 或 active 都算正常）
            if _raid_field(raid_output, "State") not in ("clean", "active", "active, resyncing", "clean, resyncing"):
                return False, "RAID状态异常"

            # 检查成员设备数量
            actual_count = _raid_field(raid_output, "Raid Devices")
            if actual_count != str(len(storage.devices)):
                return False, f"RAID成员数量不匹配 (期望: {len(storage.devices)}, 实际: {actual_count})"

        # 检查挂载点
        mount_cmd = f"mountpoint -q {mount_point} && echo 'mounted' || echo 'not_mounted'"
        mount_result = self.execute_on_host(host, mount_cmd, sudo=False)
        stdout = mount_result.get("stdout", "").strip()
        if stdout != "mounted":
            return False, f"{mount_point} 未挂载"

        # 检查 fstab 条目
        fstab_cmd = f"grep -E '^[^#]*{mount_point}[[:space:]]' /etc/fstab"
        fstab_result = self.execute_on_host(host, fstab_cmd, sudo=True)
        if not fstab_result["success"]:
            return False, f"/etc/fstab 缺少 {mount_point} 挂载条目"

        return True, f"{mount_point} 已正确挂载"

    def post_check(self, hosts: List[str]) -> bool:
        """验证磁盘挂载"""
        for host in hosts:
            node = self._get_node_config_by_ip(host)

            if node and node.storage:
                mount_point = node.storage.mount_point

                # 验证挂载
                cmd = f"df -h {mount_point}"
                result = self.execute_on_host(host, cmd)
                if not result["success"]:
                    return False

                # RAID 模式额外验证
                if node.storage.raid_level is not None:
                    raid_cmd = "mdadm --detail /dev/md0 2>/dev/null || echo 'FAIL'"
                    raid_result = self.execute_on_host(host, raid_cmd, sudo=True)
                    if "FAIL" in raid_result.get("stdout", ""):
                        self.logger.warning(f"[{host}] RAID设备 /dev/md0 验证失败")
                        return False

        return True
