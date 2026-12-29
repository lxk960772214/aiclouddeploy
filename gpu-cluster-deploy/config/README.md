# config/

| 文件 | 用途 |
|------|------|
| `cluster-<名字>.yaml` | 每个集群一份：跳板机、节点、存储、网络。`run.sh` 里 `NODE=` 指向其中一个 |
| `versions.yaml` | 所有集群共用：驱动 / CUDA / OFED 版本、安装包位置、测试工具包 |
| `cluster_batch_example.yaml` | 带注释的完整集群配置示例 |
| `versions_example.yaml` | 带注释的 `versions.yaml` 示例 |
| `plans/` | `--new-cli` 模式的执行计划，见 `src/deployment/README.md` |

`--config` 传集群 yaml 的路径，`versions.yaml` 默认从同一目录读（可用 `--versions-config` 另指）。

## 集群配置

### 节点

```yaml
cluster:
  name: "my-cluster"
  deploy_user: "root"          # 可选：步骤以哪个用户登录节点，不写 = 登录用户

jumphost:
  host: "1.2.3.4"
  port: 22
  auth:
    type: "key"                # key 或 password
    username: "root"
    private_key: "~/.ssh/id_rsa"

node_batch:
  enabled: true
  auth_template:               # 节点的登录用户
    username: "root"
    private_key: "/root/.ssh/id_rsa"   # 登录节点用的私钥：跳板机上的路径；不填则自动探测
  hosts_content: |
    10.0.0.11 node01
    10.0.0.12 node02
  roles:
    - gpu_node
  storage_template:
    type: "raid10"
    devices: [/dev/nvme1n1, /dev/nvme2n1]
    mount_point: "/ssd"
    filesystem: "xfs"
    format_disk: false         # 默认 false；要格式化必须显式写 true
```

- **不写 `jumphost` 段 = DIRECT 模式**：本机就是跳板机，直连各节点。
- 节点列表有三种写法：`hosts_content`（上例）、`hosts_file`（hosts 格式文件）、按 `base_hostname_prefix` + `base_ip_prefix` + `count` + `start_index` 生成模板。
- 个别节点单独配置写在 `nodes:`；覆盖批量节点里的某几台用 `nodes_override:`。完整写法见 `cluster_batch_example.yaml`。

### 用哪个用户登录节点

| 字段 | 行为 |
|------|------|
| `auth_template.username` | 登录用户。连通性检查、step 0d 及只读检查用它登录 |
| `cluster.deploy_user` | 之后所有步骤用它**直接登录**节点执行命令。不写 = 登录用户。写成别的用户（如 `root`）时，该用户必须已经免密（由 step 0d 配置），没跑过 0d 就会认证失败。只跑测试步骤的集群，不写或设成登录用户 |
| `auth_template.private_key` | 登录节点用的私钥。有跳板机时填**跳板机上的路径**（如 `/root/.ssh/id_rsa`；`~` 指跳板机登录用户的家目录），工具运行时取回一份本地副本用来认证，退出时删除。不填则自动探测跳板机 `.ssh` 下的 `id_rsa` / `id_ed25519` 等。所填路径在跳板机上读不到时会报警，并退回自动探测的结果。没有跳板机（本机就是跳板机）时填本机路径 |
| `auth_template.password` | 不填时，`sudo=True` 的命令不会包 `sudo`，以登录用户身份直接执行。部署用户是非 root 用户、又要跑需要提权的步骤时才需要填 |

### 字段速查

| 段 | 作用 |
|----|------|
| `cluster.deploy_user` | 步骤以哪个用户登录节点，不写 = 登录用户（见上文"用哪个用户登录节点"） |
| `jumphost` | 跳板机地址和认证 |
| `node_batch.auth_template` | 节点的登录用户和密码 / 私钥 |
| `nfs` | `enabled`、`action`（`share` / `unshare`）、`server`、`export_path`、`client_mount`；`server` 必须是节点列表里的主机名 |
| `time_sync` | `server`、`timezone`、`dns_servers` |
| `node_proxy` | 节点访问外网走的代理（`address`、`no_proxy`）；不写 = 直连 |
| `network` | RDMA 带宽测试参数、设备一致性检查，见下文 |
| `ssh_key` | `enabled`、要配免密的 `users` |
| `deployment` | `max_workers` 等并行参数 |

登录用户与部署用户的区别、认证的三层回退顺序，见 [ARCHITECTURE.md](../ARCHITECTURE.md) 的"认证参数流转"。

### 存储（高危）

| 字段 | 取值 |
|------|------|
| `type` | `single` / `raid0` / `raid1` / `raid5` / `raid10`（各 RAID 级别的差别见下表） |
| `device` 或 `devices` | `single` 用 `device`，RAID 用 `devices` 列表 |
| `mount_point` | 默认 `/ssd` |
| `filesystem` | `ext4`（默认）/ `xfs`；写别的值会在加载配置时报错 |
| `format_disk` | 默认 `false`，不格式化。要格式化必须显式写 `true`。⚠️ 2026-12-01 之前 `storage_template` 不写时默认是 `true`，依赖这一点的旧配置要补上 `format_disk: true` |

| RAID 级别 | 最少盘数 | 可用容量 | 允许坏几块盘 |
|-----------|---------|---------|-------------|
| `raid0` | 2 | 全部盘之和 | 0 块。没有冗余，坏一块数据全部丢失，只是把多块盘拼成一个大卷 |
| `raid1` | 2 | 一块盘 | N 块盘最多坏 N-1 块 |
| `raid5` | 3 | (N-1) 块盘 | 1 块 |
| `raid10` | 4 | 一半 | 每组镜像各 1 块 |

存储配置在加载时校验，写错了直接报"配置错误"、不会连集群：`single` 没写盘，`raid0` / `raid1` 少于 2 块，`raid5` 少于 3 块，`raid10` 少于 4 块；`type` 不在上表里也同样报错。

RAID 的成员盘在清盘之前会先逐块确认能被独占打开，打不开就中止，一块盘都不动，并在错误里列出查得到的占用来源。有一种占用连 `lsblk`、`fuser` 都看不到：成员盘上的文件系统用 `umount -l`（惰性卸载）摘掉过，而内核仍然持有它，例如目录曾被本机 NFS 导出。`umount` 报 busy 时先处理占用者，不要用 `-l` 掩盖。

### network

这一段里只有下面这些字段有代码在用：

| 字段 | 作用 |
|------|------|
| `compute.theoretical_bandwidth_gbps` | step 0c 的判定阈值，必须等于网卡线速。不写 `compute` 段时默认 400；写了段但不填这一项默认 100 |
| `compute.rdma_devices`、`storage.*` | 指定只测哪些设备；留空则自动选最快的 RoCE 网卡。`--step 0c` 固定测 `compute` |
| `storage.interfaces`（或旧写法 `storage_nics`） | 写了之后 step 34 的 NFS 走存储网 IP；step 45 用 `compute.interfaces` 选计算网网卡 |
| `ib_write_bw` | `duration`、`size`、`port_base`、`min_bandwidth_percent` |
| `device_consistency_check` | step 00 的检查项和容忍级别；不写 = 全部检查 + `strict`；写了不认识的字段会在加载配置时报错 |

`skip_performance_test`、`skip_inter_host_test`、`bonding` 这三个字段没有任何代码使用（前两个只是被解析，`bonding` 直接被忽略）。

`device_consistency_check.tolerance_level`：

| 级别 | 行为 |
|------|------|
| `strict` | 任何差异都失败 |
| `moderate` | 有设备缺失或编号异常就失败，只有"个别节点多出设备"时不失败 |
| `lenient` | 从不因设备差异失败，只告警 |

各节点 GPU 数量不一致时一律失败，不受级别影响。

## versions.yaml

| 段 | 作用 |
|----|------|
| `cuda`、`nvidia_driver`、`mlnx_ofed` | 版本和安装包；`mode: keep` 表示保持现状不装 |
| `nvidia_driver.fabricmanager_local_file` | fabricmanager 的本地 deb；留空则在线下载 |
| `kernel` | `mode: keep` + `keep.lock_version: true`：把当前内核固定在 GRUB 里 |
| `kdump` | step 35：崩溃转储的开关、给抓取内核预留的内存、转储目录，见下文 |
| `openssh`、`apt_mirror` | OpenSSH 最低版本、APT 换源 |
| `nccl` | step 25 的 NCCL 安装 |
| `test_packages` | 步骤 40 到 46：工具包位置、节点侧目录、编译策略、各项测试的参数 |

**安装包从哪来**（优先级从高到低，都没有就报错）：

1. `local_file`：控制机上的文件，先上传到跳板机
2. `download_url`：在跳板机上下载
3. 跳板机的 `/tmp/<文件名>` 已有文件

**`test_packages` 里的路径分两类，不能混：**

| 类别 | 字段 | 在哪 |
|------|------|------|
| 控制机路径 | `packages_dir`、`nccl`、`nccl_tests`、`gpu_burn`、`openmpi`、`cublas_bench`、`cublas_bench_cuda13`、`stream`、`cublas_cuda12_compat` | 本地上传用；包路径相对于 `packages_dir` |
| 节点侧路径 | `work_dir`、`toolkit_dir`、`result_dir`、`log_dir`、`build_dir` | 原样拼进节点命令 |

两类都支持相对路径（基于项目根目录）。节点侧路径可以用 `${work_dir}` 这样的占位符；引用了没配置的字段会在加载配置时报错。

### 测试步骤的参数

性能测试步骤 40 到 46 的做法与 aicloud-platform 的同名测试一致。下面的参数都写在 `test_packages` 下，不写就用默认值，带注释的完整写法见 `versions_example.yaml`。

| 步骤 | 参数 | 默认行为 |
|------|------|------|
| 40 cuBLAS | `cublas_t`、`cublas_t_ddd`、`cublas_t_sss`、`cublas_warmup` | 迭代次数 200；FP64 为 5，FP32 为 10；正式计时前预热 20 次 |
| 41 NCCL 单机 | `nccl_test_size`、`nccl_test_items`、`nccl_test_algos` | 测 all_reduce 和 alltoall 两个原语，各按默认算法跑一遍
| 43 sysbench | `sysbench_time` | 线程数从 1 倍增到满核，每档 30 秒 |
| 44 GPU Burn | `gpuburn_duration`、`gpuburn_modes`、`gpuburn_temp_warn_c`、`gpuburn_temp_max_c` | 只测 Tensor Core 一档
| 45 NCCL 多节点 | `nccl_test_size`、`nccl_multi_test_items` | 测 4 个原语 |
| 46 STREAM | `stream`、`stream_array_size`、`stream_channels`、`stream_mtps`、`stream_triad_gbs_min` | 源码包 `packages/STREAM-master.zip`；每个数组 1 亿个元素 |
| 47 报告 | `report_audience`、`report_baseline`（另沿用 46 的 `stream_channels`、`stream_mtps`） | 输出到控制机的 `report/`：Markdown、HTML，以及原始数据包 `bundle_*.tar.gz`；`report_audience: customer` 生成给客户看的口径，见下文 |

两点说明：

- **cuBLAS 的精度按 GPU 取舍**：A100、A800 没有 FP8 Tensor Core，不测 FP8（`qqssq`）；其它按规格表支持的型号 8 种精度都测。
- **测试程序按 CUDA 版本各有一份**：`packages/cublasMatmulBench_cu12`（配置项 `cublas_bench`）和 `cublasMatmulBench_cu13`（`cublas_bench_cuda13`）。步骤 40 查看节点上有哪些主版本的 cuBLAS 库，用版本一致的那份：CUDA 12 的节点用 cu12，CUDA 13 的节点用 cu13，都不需要额外的库。
- **对应的那份缺失时**：用另一份，并按参考项目的办法补运行库。例如控制机上没有 cu13，就在 CUDA 13 的节点上运行 cu12，步骤 40 会缺的 `libcublasLt.so.12` 补上：先在节点上找同名库，找不到就用 `cuda12_compat-libs.tar.gz`（CUDA 12 运行库，约 676 MB，放法见 `versions_example.yaml`）。两份都不能用时，步骤直接说明原因，不会对每张卡逐个重试。

判定方式：

- **41、43、45**：只确认测试跑出了有效结果，不设性能阈值（与平台一致，是否达标由人看数值）。
- **40**：每张卡每种精度都必须有算力数值；比最快的卡低 5% 以上的提示为慢卡。
- **44**：有掉卡、计算错误或温度达到 90℃ 判失败；算力比最快的卡低 10% 以上、或温度超过 88℃ 给出告警。
- **46**：配了 `stream_triad_gbs_min` 时按验收值判定；否则看实测值占理论带宽的比例：不低于 85% 通过，60% 到 85% 告警，低于 60% 失败。很多机型的内存条编号里没有通道名，读不到理论带宽，这时只记录实测值，可以按机型配置 `stream_channels`（例：2 路、每路 8 通道写 16）。

GPU Burn 的档位在配置里写 `gpuburn_modes: [tc]`，或者不改配置、运行时在命令行加参数：`--gpuburn-modes tc` 只测 Tensor Core；`--gpuburn-modes dp --gpuburn-modes sp --gpuburn-modes tc` 三档都测。命令行参数优先于配置文件。

### 报告的口径

报告有两种口径。默认是内部口径，按上面的判定方式对照理论值和验收线。给客户看的报告用客户口径：在 `test_packages` 下写 `report_audience: customer`，或者运行时加 `--report-audience customer`（命令行优先）。

客户口径的报告每一项只有实测值和结论，不出现理论值、验收线和"仅记录"。结论由实测值与参照数据的差距得出：差距在容差内为达标，超过容差为告警，超过告警上限为不达标。

| 测试项 | 容差 | 告警上限 |
|------|------|------|
| cuBLAS 各精度 | 5% | 15% |
| GPU Burn 平均算力、NCCL 带宽、STREAM、sysbench | 10% | 20% |

单张显卡的算力同样按上表的容差比较。GPU Burn 的每卡结论和温度、STREAM 各次运行的稳定性、Scale 与 Copy 是否接近、sysbench 的多线程扩展效率（不低于 85%）不与参照数据比较，按测试本身的要求判定。

参照数据默认用工具里记录的那一份（`src/report/customer.py` 的 `RECORDED_BASELINES`）：A100 记录的是 2026-12-23 `kworker-02-gpu`、`kworker-23-gpu` 两次测试的结果，每一项取两台中较好的值。所以客户口径不需要别的参数，只测一台节点也能出报告，现场一台节点出一份报告。

要换成别的参照数据（例如被测机器的 CPU、内存型号与 02、23 不同，STREAM 和 sysbench 的数值会不一样），用 `--report-baseline` 指定同一机型的测试数据（采集目录或 `bundle_*.tar.gz`），可以重复写多次；也可以在 `versions.yaml` 里配置：

  ```yaml
  test_packages:
    report_audience: customer
    report_baseline:            # 相对路径基于项目根目录
      - report/bundle_xxx.tar.gz
      - report/bundle_yyy.tar.gz
  ```

每一项取这些数据里各节点的最佳值，被测的每台节点都与它比较，被测的节点之间不再互相比较。参照数据里没有的项（例如后来新增的测试项）以本次被测的其它节点为参照。

```bash
python src/main.py --config config/cluster-xxx.yaml --step 47 --report-audience customer
python src/main.py --config config/cluster-xxx.yaml --step 47 --report-audience customer \
    --report-baseline report/bundle_xxx.tar.gz --report-baseline report/bundle_yyy.tar.gz
# 拿采集数据在别的机器上重新生成
python src/report/render.py report/bundle_xxx.tar.gz -o report --audience customer
```

客户口径目前只支持 A100，被测节点和参照数据都要求是 A100。条件不满足时步骤 47 会说明原因并停止，原始数据包照常保留；它不会改用内部口径生成报告。

### kdump（step 35）

```yaml
kdump:
  enabled: true
  crashkernel: "auto"       # auto = 按物理内存分档；也可以直接写大小，如 "4G"
  crash_dir: "/var/crash"   # vmcore 在节点上的存放目录
```

| 字段 | 作用 |
|------|------|
| `enabled` | 不写或 `true`：安装并配置 kdump；`false`：这一步不做任何事 |
| `crashkernel` | 开机时给抓取内核预留的内存。不写或 `auto` 按下表分档；写 `512M`、`2G` 这种单个大小则各节点都用它 |
| `crash_dir` | 转储目录，必须是节点上的绝对路径。目录不存在时新建，已有的不改权限 |

`auto` 时的分档与 aicloud-platform 一致：

| 物理内存 | 预留 |
|------|------|
| 不到 2 GB | 128M |
| 2 GB 到 4 GB | 256M |
| 4 GB 到 16 GB | 512M |
| 16 GB 到 64 GB | 1024M |
| 64 GB 以上 | 2G |

三点说明：

- **crashkernel 要重启才生效**。它是内核启动参数：重启之前这一步报告"已配置，等待重启后生效"，重启之后再运行一次 `--step 35` 确认。
- **会替换 Ubuntu 自带的 crashkernel 设置**。kdump-tools 软件包在 `/etc/default/grub.d/kdump-tools.cfg` 里自带一个按内存分档的设置（128 GB 以上预留 4 GB）。这一步把它改成上表的值或你填的值，原文件留一份 `.bak`。想保留 4 GB 就写 `crashkernel: "4G"`。
- **节点必须用 GRUB 启动**。没有 `/boot/grub/grub.cfg` 时这一步失败并说明原因。

这三个字段以外的字段名、不是绝对路径的 `crash_dir`、带区间的 crashkernel（如 `128G-:4096M`）都会在加载配置时报错，不会连上节点才发现。

以非 root 用户跑测试（例如 `deploy_user: ubuntu`）时，`work_dir` 必须是该用户有写权限的目录。STREAM 读内存信息需要 root，读不到不影响测试本身。
