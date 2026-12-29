# src/steps/

每个部署步骤是一个类，继承 `base.py` 的 `BaseStep`；`--step` 传的 ID 就是类的 `step_id`。

## 注册表

`__init__.py` 里的 `ALL_STEPS` 是唯一的注册表：`STEP_MAP` 由它生成，`main.py` 只认 `STEP_MAP` 里的 ID。
**步骤没加进 `ALL_STEPS` 就等于不存在**（曾经 step 0c 写好了却没注册，`--step 0c` 静默空转）。ID 写错时 `main.py` 会在连集群之前报错并列出可用 ID。

## 生命周期

```
run() → pre_check → is_configured（逐节点） → execute → post_check
```

- 所有节点 `is_configured()` 都返回 True 时整步跳过。True 只能表示"目标状态已达成"或"明确无需动作"，"找不到 / 检查异常 / 无法判断"一律返回 False。
- 只读检查和每次都要跑的测试步骤设 `skip_if_configured = False`（现有：00、0a、0b、40 到 47、99）。0c 没实现 `is_configured`，默认恒为 False，也是每次都执行。
  测试步骤的 `is_configured()` 即使回答"测试工具已存在"，也不会因此跳过——2026-12-22 之前 40 / 42 / 43 就是因为这一点，在装过工具的节点上报"已配置，跳过"而不测试（`ARCHITECTURE.md`"性能测试步骤"常见坑 4）。
- `post_check()` 只做只读校验，不要在里面重跑 `execute()`。

为什么是这几条、违反后的真实事故，见 `ARCHITECTURE.md` 的修改原则 10、15、20 和"事故档案"。各步骤的内部流程与踩过的坑也在那里，按 `step_XX` 章节查找。

## 阶段与步骤

不带 `--step` / `--phase` 运行时，按阶段 0 到 6 依次执行，最后跑 99。阶段 8（性能测试）和 9（输出报告）不在完整部署里，要用 `--phase 8`、`--phase 9` 单独执行。

**阶段 0 · 预检查**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 00 | 设备一致性检查 | 否 | 否 | 只读；比对各节点的 RDMA、以太网、GPU 设备，容忍级别见 `config/README.md` |

**阶段 1 · 初始化**（0d 之后节点间才有免密，后面的步骤依赖它）

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 0d | 设置 SSH 免密登录 | 是 | 否 | |
| 0e | 禁止 SSH 密码登录 | 是 | 否 | |
| 0f | 配置 DNS | 是 | 否 | |
| 0g | 配置节点联网代理 | 是 | 否 | `node_proxy` 未配置时自动跳过 |
| 09 | 设置主机名和 hosts 绑定 | 是 | 否 | 含节点间互相免密 |
| 01 | 安装依赖软件包 | 是 | 否 | |

**阶段 2 · 系统检查**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 0a | 节点连通性测试 | 否 | 否 | 只读；只登录每台节点执行一条查询命令，确认登录用户（以及与它不同的部署用户）能登录，不做任何配置 |
| 0b | 网络连通性检查 | 否 | 否 | 节点间 ping、DNS、HTTP；见 `src/network/README.md` |
| 0c | RDMA 网络测试 | 否 | 否 | 在节点上起 `ib_write_bw`；见 `src/network/README.md` |
| 02 | 检查内核版本一致性 | 否 | 否 | |
| 02b | 安装指定内核版本 | 是 | 是 | 仅 `kernel.mode: specify` 时 |
| 03 | 检查 glibc 版本一致性 | 否 | 否 | |
| 04 | 检查 OpenSSH 版本 | 否 | 否 | CVE-2024-6387 |

**阶段 3 · 系统配置**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 05 | 设置 sudo 免密 | 是 | 否 | |
| 06 | 挂载数据盘 | 是 | 否 | 单盘 / RAID0 / RAID1 / RAID5 / RAID10；⚠️ 受 `format_disk` 控制，会清盘 |
| 07 | 设置 MSR | 是 | 否 | 5090 + Intel 5 代 CPU 机型 |
| 08 | 配置 rc.local | 是 | 否 | |
| 15 | 禁止系统自动更新 | 是 | 否 | |
| 16 | 固定内核版本 | 是 | 否 | |
| 17 | 更改时区和更新系统时间 | 是 | 否 | |
| 18 | 禁用 IPv6 | 是 | 否 | |
| 19 | 触发 vmcore 日志和禁止系统休眠 | 是 | 否 | 让内核在进程挂死时 panic |
| 35 | 配置 Kdump 崩溃转储 | 是 | 是 | 安装 kdump-tools，预留 crashkernel，panic 后生成 vmcore；重启后再运行一次本步骤确认生效 |
| 12 | 设置 CPU 性能模式 | 是 | 否 | |
| 13 | 设置文件描述符 | 是 | 否 | |

**阶段 4 · 用户与权限**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 10 | 创建 ubuntu 用户 | 是 | 否 | uid / gid 1000 |

**阶段 5 · GPU 与网络驱动**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 20 | 安装 Mellanox 驱动 | 是 | 是 | MLNX_OFED |
| 21 | 禁用 nouveau 驱动 | 是 | 是 | |
| 22 | 安装 NVIDIA GPU 驱动 | 是 | 是 | 会先卸载旧版本 |
| 23 | 安装 nvidia-fabricmanager | 是 | 否 | 有 NVLink 的节点才装 |
| 24 | 安装 CUDA Toolkit | 是 | 否 | |
| 25 | 安装 NCCL 通信库 | 是 | 否 | |
| 26 | RDMA 设备 rail 统一命名 | 是 | 否 | rail N（IP `10.100.N.x`）→ `mlx5_N`，带开机自愈 |
| 27 | 设置 GPU 持久模式 | 是 | 否 | |
| 28 | 加载 NVIDIA 内核模块 | 是 | 是 | nvidia_peermem、IBGDA |

**阶段 6 · 高级配置**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 29 | 关闭 ACS | 是 | 否 | GPU Direct RDMA |
| 30 | 配置时间同步 | 是 | 否 | chrony |
| 34 | 配置 NFS 网络存储 | 是 | 否 | |

**阶段 7 · 验证**

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 99 | 最终验证 | 否 | 否 | 逐项检查各步骤的结果，生成报告 |

**阶段 8 · 性能测试**（不在完整部署里，用 `--phase 8` 执行）

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 40 | CUBLAS 基准测试 | 否 | 否 | 每张卡 8 种精度；没有结果的带 `-p=0` 重试，仍没有则失败；卡间偏差超过 5% 提示慢卡 |
| 41 | NCCL 单机多卡测试 | 是 | 否 | 默认测 all_reduce 和 alltoall；没有有效结果的原语算失败；档位见 `config/README.md` |
| 42 | NCCL 显卡配对测试 | 否 | 否 | 相邻两卡一组；带宽不到最快一组 60% 的给出提示 |
| 43 | Sysbench CPU 测试 | 否 | 否 | 线程数从 1 倍增到满核；安装 sysbench 前先模拟，方案里含卸载就拒绝 |
| 44 | GPU Burn 测试 | 否 | 否 | 默认只测 Tensor Core，可用 `gpuburn_modes` 或 `--gpuburn-modes` 选 dp / sp / tc；掉卡、计算错误或温度达到 90°C 判失败 |
| 45 | NCCL 多节点测试 | 是 | 否 | 用 OpenMPI；4 个原语；先检查各节点的 nvidia-peermem |
| 46 | STREAM 内存带宽测试 | 是 | 否 | CPU 内存带宽；按验收值或理论带宽利用率判定 |

**阶段 9 · 输出报告**（不在完整部署里，用 `--phase 9` 执行）

| ID | 名称 | sudo | 重启 | 说明 |
|----|------|:----:|:----:|------|
| 47 | 性能测试报告 | 否 | 否 | 汇总 40~46 的结果，逐项对比理论值和验收线，输出 Markdown 和 HTML；加 `--report-audience customer` 按客户口径生成：每项只列实测值和结论，结论由实测值与参照数据的差距得出（参照数据默认是工具里记录的 A100 测试结果，可用 `--report-baseline` 指定别的；目前只支持 A100）；原始数据打包到 `report/bundle_*.tar.gz`，拿到别的机器上可用 `python src/report/render.py` 重新生成 |

性能测试步骤（40 到 46）的目录、参数和判定方式见 `config/README.md` 的 `test_packages` 一节；判定口径和实现约束见 [ARCHITECTURE.md](../../ARCHITECTURE.md) 的"性能测试步骤"和"性能测试报告"。

无法从控制机连到节点、只能手工拷文件时，在节点上运行 `bash scripts/collect_hardware_information.sh`（建议用 root），把生成的 `hardware_<主机名>.tgz` 拷到放有结果文件的目录里解压，再用 `src/report/render.py` 出报告。

步骤 19 让内核在进程挂死或软锁死时 panic，步骤 35 让 panic 之后能把内存转储成 vmcore（kdump）。35 按 `versions.yaml` 的 `kdump` 段配置，写法见 `config/README.md`。工具不会重启节点：重启前运行时它报告"已配置，等待重启后生效"，此后的 step 99 也把这一项记为告警而不是失败；重启后再运行一次 `--step 35`，显示"已配置，跳过"就说明已经生效。

测试步骤在节点上写的结果文件（`result_dir` 里的 `all_reduce_perf_<主机名>.log` 等 NCCL 原语文件、`gpuburn_<档位>_<主机名>.log`、`stream_<主机名>.log`、`sysbench_<主机名>.log`、`cublas_<主机名>.log`）是步骤 47 生成报告的数据来源，改动文件名时要同步 `src/report/analyze.py`。结果目录是各台节点共用的，节点改过主机名后旧文件会留在里面；步骤 47 只采集、只分析文件名以本节点主机名结尾的文件，其它主机名的文件会被跳过并在日志和报告里注明。

`cublasMatmulBench` 是预编译程序，`packages/` 下按 CUDA 主版本各有一份：`cublasMatmulBench_cu12` 和 `cublasMatmulBench_cu13`。步骤 40 按节点上的 CUDA 版本选用一致的那份（CUDA 13 的节点用 cu13）。对应的那份缺失时用另一份：CUDA 12 版的程序在 CUDA 13 的节点上缺 `libcublasLt.so.12`，步骤会先在节点上找同名库，找不到就把 `packages/cuda12_compat-libs.tar.gz`（配置项 `cublas_cuda12_compat`）解压到 `toolkit_dir/cuda12_compat` 并在运行时加入库路径。

"重启"是类的 `requires_reboot` 标记：**工具不会自动重启节点**，这些步骤执行后需要人工重启。

## 加新步骤

1. 新建 `step_XX_name.py`：

```python
from typing import List
from src.steps.base import BaseStep, StepResult, StepStatus


class StepXXName(BaseStep):
    step_id = "XX"
    step_name = "步骤名称"
    step_description = "一句话说明"
    requires_sudo = False

    def is_configured(self, host: str) -> tuple:
        """目标状态是否已达成。没实现的默认返回 False（每次都执行）"""
        result = self.execute_on_host(host, "test -f /path/to/marker && echo yes || echo no")
        # 标记用 yes/no 这类无歧义词，用 == 精确匹配
        return result.get("stdout", "").strip() == "yes", "文件不存在"

    def execute(self, hosts: List[str]) -> StepResult:
        # execute_batch 返回 ExecutionSummary：failed / successful 是台数，results 是逐主机结果
        summary = self.execute_batch(hosts, "your-command", sudo=self.requires_sudo)
        success = summary.failed == 0
        return StepResult(
            step_id=self.step_id, step_name=self.step_name,
            status=StepStatus.SUCCESS if success else StepStatus.FAILED,
            message=f"成功 {summary.successful}/{summary.total_hosts}",
        )
```

2. 在 `__init__.py` 里把类加进 `ALL_STEPS`，并在 `STEP_METADATA` 登记分类。
3. 需要进全量部署的，在 `src/main.py` 的 `phase_steps` 里登记到对应阶段。
4. 在上面的表里加一行。
5. 修过 bug 的话，按 `ARCHITECTURE.md` 的维护协议回写"常见坑"。
