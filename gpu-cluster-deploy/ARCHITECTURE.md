# GPU Cluster Deploy 代码架构

## 本文档的维护协议（先读这节）

这份文档的目标读者是**接手维护的 AI 或人类**，它是"代码看不出来的约束"的唯一存放地。代码本身能表达的（函数做什么、字段有哪些）不写在这里；只有"为什么这样设计、踩过什么坑、什么改动会牵连什么"才写。

维护规则：

1. **修一个 bug → 必须回写**：在对应步骤章节追加一条"常见坑"，格式固定为 `症状 → 根因 → 修复原则`。不复盘的 bug 等于没修——下次换个形式还会踩。
2. **重大事故 → 进"事故档案"**：带日期、带完整因果链。案例比原则好检索，LLM 和人都一样。
3. **改数据流/编排/认证 → 更新对应章节的图**：图过时比没有图更危险。
4. **每条坑只写约束，不写流水账**：一句话能说清的根因不要写成三段论。
5. **修改原则清单是改任何代码前的 checklist**（见文末），新增原则需注明动机。

分工：使用说明（怎么配置、怎么跑、有哪些步骤、怎么测试）写在各子目录的 README 里（`config/`、`src/steps/`、`src/network/`、`src/deployment/`、`tests/`）；本文档只写代码看不出来的约束，两边不要重复。

诊断入口：**"部署报成功但实际没配置"** → 几乎必然是 `is_configured()` 误报 True，直接去该步骤的 `is_configured` 检查语义（是"目标状态已达成"还是"无需动作"，两者不能混）。真实案例见事故档案 2026-08-21。

## 陷阱速查索引

按"症状"组织，用于快速定位，详情见各章节：

| 症状/场景 | 根因 | 核心原则 |
|-----------|------|----------|
| 部署成功但目标没配置 | `is_configured` 把"配置缺失/异常"返回成 True | 配置缺失≠已配置；只有"明确无需动作"才返回 True |
| 步骤被莫名跳过 | echo 标记子串误判（`"found" in "not_found"` 为 True） | 标记用 `yes`/`no` 无歧义词，`==` 精确匹配 |
| `mode=keep` 时子选项没生效 | `is_configured` 只看 mode 不看子选项（如 `keep.lock_version`） | mode 与子选项必须联动判断 |
| `nfs.server` 写了不生效 | `nfs_server_node` 按角色查找，不看该字段 | 显式配置字段必须被消费，否则等于诱导误配 |
| RAID 每次运行多一份配置 | `mdadm --detail --scan >> mdadm.conf` 追加 | 幂等操作用覆盖（`>`）而非追加（`>>`） |
| mdadm create 报签名残留 | nvme 旧分区/超级块未清 | 先 wipe（zero-superblock + wipefs + dd 清头部）再 create |
| nvidia-smi 驱动用户态断裂 | `apt purge 'libcuda*'` 误伤驱动库 | 批量 purge 通配符先想清楚会命中谁 |
| `dpkg -l` 查不到已装的驱动库 | `.run` 包安装不走 dpkg | 验证手段要与安装手段同源（`ls`+`ldconfig -p`） |
| sed 替换出双重路径 | 目标串是其他串的子串（`/usr` ⊂ `/usr/local/cuda`） | sed 前确认目标串有唯一锚点 |
| PTX `unsupported toolchain` | toolkit 版本高于 driver 的 JIT 能力 | toolkit 与 driver 版本对齐，不追新 |
| fabricmanager 装完拓扑降级 | 分支与驱动主版本不一致 | 版本主分支严格对齐（590 驱动配 590 FM） |
| dpkg -i 装完包不可用 | 不解析依赖，包停在未配置态 | `dpkg -i ... || apt-get install -f -y` |
| 节点有密码却走了密钥认证 | 认证回退链中 password 传入后 private_key 被默认值覆盖 | 认证三层回退有隐式耦合，改 ssh_manager 前读"认证参数流转" |
| 重复执行覆盖用户自定义内容 | 全量覆盖 /etc/exports、rc.local 等 | 先备份，只追加/修改必要部分 |
| 命令执行正常，`put_file`/上传却 Permission denied | 跳板机上原生 `scp` 中转依赖 跳板机→节点 免密，未跑免密分发的集群必然失败 | 文件传输与命令执行必须走同一条隧道连接、同一套认证；见事故档案 2026-09-07 |
| 批量脚本秒退 exit_code=-1 且无 stderr、手动跑却正常 | `pkill -f xxx` 把执行脚本的 bash 自杀（bash -c 的命令行=脚本文本，脚本内任何位置出现关键字都会被匹配） | SSH 通道内禁用 `pkill -f`，按 PID 杀并跳过 `$$`；见事故档案 2026-09-11 |
| `.deb` 被 chmod +x 当脚本执行报 `!<arch>` | `versions.yaml` 的 `nvidia_driver.local_file` 错填了 fabricmanager 的 deb | 驱动安装包必须是 `.run` 安装器，配置里相邻字段极易复制错 |
| lsmod 里有模块、卸载却报 not found | `modprobe -r` 按 /lib/modules 文件查找，模块文件被清理后对内存中已加载模块失效 | 卸载已加载模块用 `rmmod`（直接操作内核），`modprobe -r` 作回退 |
| `format_disk: false` 却照样 wipefs/dd 清了盘 | RAID 路径的 format_disk 守卫只放在"RAID 已存在且正确"分支，RAID 不存在时无条件走重建清盘 | 破坏性操作的守卫必须在进入破坏流程**之前**，且单盘/RAID 两条路径都要有；见事故档案 2026-09-11 step 06 |
| `mdadm --create` 报 Device or resource busy，lsblk 却无挂载 | 成员盘被 LVM 的 dm 设备（如 workdirvg-workdirlv）持有，umount 管不到 dm 层 | 清盘前先释放 dm 占用：vgchange -an，PV 头已被清掉时兜底 dmsetup remove；见事故档案 2026-09-11 step 06 |
| LVM 明明刚释放，mdadm create 时又 busy 了 | wipefs/dd 的 udev 事件触发 LVM 自动激活（`pvscan --cache -aay`），签名未清的分区上的 VG 被重新拉起；dd 只清盘头 10MB，够不到深处分区的 PV 头 | wipe 必须覆盖全部子分区签名（`wipefs -a 盘*`）+ `partx -d` 强删内核分区表 + create 前"验证-重试"循环；见事故档案 2026-09-11 step 06 |
| 节点 RDMA 名字对齐了，重启后又乱了 | `rdma dev set` 只写运行时，无持久化机制；且默认枚举跨机型不一致（同号不同 rail），开机后必须重新收敛 | RDMA 改名必须配 systemd oneshot 自愈脚本（每次按 IP 重新推导 rail），`is_configured` 命名+持久化双条件；见事故档案 2026-09-12 |
| awk 匹配 rdma link 的设备名全落空 | `$2` 是 `mlx5_0/1`（含端口后缀），与 `mlx5_0/` 全等比较永假 | 提取设备名要么 `sub(/\/.*/,"")` 截断，要么用 `$2 ~ "^mlx5_N/"` 正则；见事故档案 2026-09-12 |
| 无 `jumphost` 的 DIRECT 配置加载即退出，报"跳转服务器配置缺失" | `validate()` 沿用"必有跳板机"时代的强制校验，与运行模式约定脱节 | 校验项必须与受支持的运行模式对齐，模式性"缺失"（jumphost=None 即 DIRECT）不是配置错误 |
| 配置显式写了 `private_key`（ed25519）却仍生成新 RSA 密钥对、装到节点 `id_rsa` | 源密钥逻辑只认跳板机 `~/.ssh/id_rsa.pub`，看不见就重新生成；显式配置的密钥字段无消费方（原则11）；pub/priv 异名拼成错配对 | 显式配置的密钥必须被消费（作为源密钥沿用）；节点密钥文件名跟随类型（ed25519→id_ed25519）；pub/priv 同名配对 |
| [27] Persistence Mode 实际 Enabled，批量验证却计失败 | 验证用 `systemctl is-active x && nvidia-smi ...`：`Type=oneshot` 无 `RemainAfterExit` 的服务 ExecStart 完即退出，is-active 返回 inactive（退出码3）短路了 `&&`，真实检查没跑 | 目标状态验证看效果本身（nvidia-smi Persistence Mode），不拿服务 active 状态做代理；oneshot 常驻单元加 `RemainAfterExit=yes`；步骤的 verify 结果必须参与 StepResult 判定，不能无条件返回 SUCCESS |
| [34] 改一行 exports 就 `systemctl restart nfs-server`，重启波及 NFS 服务器上其他工具外节点的存量挂载 | restart 会停再起守护进程，服务端进入宽限期，所有已挂载客户端（exports 里 10.100.0.0/16 等存量客户端）的 hard 挂载 IO 会卡住直到服务恢复 | exports 变更热加载即可：`exportfs -rav` 原子重读 /etc/exports，不中断已有挂载；restart 只留给服务未运行的场景（`is-active \|\| start`），enable 用 `is-enabled \|\|` 守卫 |
| [16] `versions.yaml` 写了 `keep.lock_version: true`，内核却从未被锁定、重跑也一直跳过 | `KernelConfig.keep` 在 config_loader 里是 **dict**，代码用 `getattr(keep, 'lock_version', False)` 属性访问——dict 没有该属性，永远返回默认值 False，锁定逻辑整体变死代码 | dict 型配置必须用 `.get()` 读；带默认值的 getattr 会静默吞掉读不到的配置 |
| [16] GRUB 锁的是 5.15.0-119、系统实际跑 5.15.0-187，`is_configured` 却报"已配置"，重跑也不修正 | 锁定版本与运行内核不一致时仍返回 True（"锁定配置已设置"），幂等跳过永不收敛；重启会回退旧内核，GPU/MLNX 模块是为运行内核编译的，有加载失败风险 | `is_configured` 校验"锁定版本 == uname -r"，不一致返回 False 让步骤重新锁定到当前运行内核 |
| [04] openssh 升级后仍报"存在漏洞"且看不到失败原因 | 升级命令的 stderr/退出码被丢弃（只靠复检版本反推）；复检不取 `split('\n')[0]`，dpkg -l 多行输出（rc 残留包）时版本比较必失败；MIN_SAFE_VERSION 硬编码，`openssh.min_version` 配置不生效 | 远程命令的失败输出必须落日志；解析 dpkg/grep 输出统一取第一行；阈值类常量从配置读取、类常量只做兜底 |
| [22] 卸载驱动 `rmmod nvidia` 报 "Module nvidia is in use"，卸载不干净 | 训练/DCGM/监控进程占着 `/dev/nvidia*`，脚本只杀了 persistenced/fabricmanager | rmmod 前先 `fuser -k /dev/nvidia*`（fuser 无 pgrep -f 的自杀问题）；k8s 场景 device-plugin 会被重建重新占用，杀完立即 rmmod 不留长等待 |
| `--step X` 没有任何步骤输出却报"部署成功" | 步骤 ID 写错（`--step 0`，实际是 `00`）或步骤没进 `ALL_STEPS`（如 0c），main.py 对不认识的 ID 静默跳过 | 步骤 ID 在进 SSH 之前校验并报错；新步骤必须注册进 ALL_STEPS；见 step_00 常见坑 1、step_0c 常见坑 1 |
| 只读检查步骤整步被跳过 | `is_configured()` 把"一次性检查、没有持久状态"返回成 True | 只读检查设 `skip_if_configured = False`；True 只表示"目标已达成/明确无需动作"（原则10）；见 step_00 常见坑 1 |
| 测试步骤报"成功"却没有测试结果（日志：`N 台主机已配置，跳过`） | 测试步骤 40 / 42 / 43 的 `is_configured()` 以"测试工具已存在 / 已安装"为准，工具装过一次之后整步被幂等跳过 | 每次都要跑的测试步骤一律 `skip_if_configured = False`，"工具已安装"不等于"测试已做"；见"性能测试步骤"常见坑 4 |
| `--step` 每一步都告警"没有关联的阶段"，进度报告和 HTML 报告里没有这些步骤 | 指定步骤执行时没有开阶段，日志器不知道步骤归哪个阶段，登记被直接丢弃 | 指定步骤统一归入一个阶段登记；见"步骤编排"的 `--step` 阶段登记 |
| 读完一个大文件后命令再也不返回（GPU Burn 结尾读 6.5 MB 日志，只能 Ctrl+C） | `recv_exit_status()` 先于读输出：输出超过 SSH 通道窗口（paramiko 默认 2 MB）后对端被写满，不再发退出码 | 先读完 stdout / stderr 再取退出码（`SSHConnection._read_command_output`）；见"性能测试步骤"常见坑 5 |
| cuBLAS 每张卡每种精度都报 `error while loading shared libraries: libcublasLt.so.12` | 预编译程序是按 CUDA 12 编译的，节点只装了 CUDA 13 | 按节点的 CUDA 版本选用对应的程序（cu12 / cu13）；缺的那份用补运行库兜底； 运行前用 `ldd` 检查一次；缺的库先在节点上找，找不到用本地的 CUDA 12 运行库包补齐；见"性能测试步骤"常见坑 6 |
| A100 上 cuBLAS 因缺 FP8 结果整步失败 | 这型 GPU 没有 FP8 Tensor Core，却照样测 FP8 | 测试项按硬件能力取舍：预编译工具运行前先自检能否加载、支持什么；不支持的精度记为"不适用" |
| 报告里 GPU Burn 有多张卡 0 GFLOPS、NCCL 的数值和单步运行时不一致 | 结果目录是共用的，节点改过主机名后旧文件还留在里面；分析按文件名顺序遍历，排在后面的旧文件把本次的覆盖了 | 采集和分析都只认文件名里是本节点主机名的结果文件；见 step 47 常见坑 1 |
| cuBLAS FP64 实测 19.4 TFLOPS，报告却写"占理论峰值的 200%" | 理论值取的是向量峰值 9.7 TFLOPS，而 FP64 矩阵乘走 FP64 Tensor Core（峰值 19.5） | 理论值按实测项实际使用的执行单元取；实测超过理论值时先查理论值；见 step 47 常见坑 2 |
| 测试跑完了，要一份对比理论值的报告只能手工翻日志 | 没有汇总：各步骤各写各的结果文件，理论值、验收线散落在参考项目里 | 采集与排版分离、排版只依赖标准库（`src/report/`，步骤 47），离线机器也能直接出报告 |
| 健康集群被判"设备不一致" | 编号连续性检查把 rail 卡之外单独编号的卡（`mlx5_14`）当成缺了 8 号卡 | 编号检查只报相邻编号之间的单格缺口；见 step_00 常见坑 2 |
| 检查步骤判失败，日志里却找不到原因 | 差异明细只放进 StepResult，从不落日志 | 检查类步骤的每条差异/告警必须落日志；见 step_00 常见坑 3 |
| 健康节点报"GPU 没有有效的NUMA节点" | nvidia-smi 的 PCI 地址（16 位 domain、大写）直接拼 sysfs 路径（4 位 domain、小写） | PCI 地址先归一再拼 sysfs 路径；见 step_00 常见坑 4 |
| 健康节点报"GPU 没有NVLink连接" | `nvlink --status` 的输出不带对端 GPU，匹配 "to GPU N" 的正则永远不命中 | NVLink 对端取 `nvidia-smi topo -m` 矩阵；见 step_00 常见坑 5 |
| 批量配置（`storage_template`）没写 `format_disk`，step 06 却格式化了盘 | 加载器对 `storage_template` 默认 True，`nodes[].storage` 默认 False，文档写的是 false | 破坏性开关的默认值在所有配置路径上一致且取安全的一侧；见 step_06 常见坑（2026-12-01） |
| 存储配置写错（`raid10` 只给 2 块盘、类型拼错）加载时不报错 | 模型按 `StorageType` 枚举比较，加载器给的是字符串，校验恒不命中；且批量节点不查存储 | 模型字段是"加载器给字符串、手工构造给枚举"的混合形态时，比较和序列化都要兼容；校验要覆盖所有配置写法；见 step_06 常见坑（2026-12-01） |
| 节点上是 RAID10，配置改成 RAID1（成员盘不变）却报"已配置"、重跑也直接沿用 | step 06 用子串判断级别，`"Raid Level : raid1"` 是 `"Raid Level : raid10"` 的一部分 | 解析 `mdadm --detail` 按整行精确取值（`_raid_field`）；RAID 级别只在 `StorageConfig` 定义一处；见 step_06 常见坑（2026-12-29） |
| `mdadm --create` 报 `Device or resource busy`，而 lsblk 没有挂载点、holders 为空、fuser 也没有结果 | 盘上的文件系统被 `umount -l`（惰性卸载）摘掉了挂载点，内核仍持有它（常见来源：目录被本机 NFS 导出，nfsd 一直持有） | 以"能否独占打开"判断盘是否可用，并在清盘之前预检；查不到占用者时提示惰性卸载；见 step_06 常见坑（2026-12-29） |
| `filesystem: xfs` 加 `format_disk: true`：RAID 创建成功，格式化报 `mkfs.xfs: invalid option -- 'F'` | 强制覆盖的开关写死成 `-F`（那是 mkfs.ext4 的），mkfs.xfs 是小写 `-f` | 开关按文件系统从 `StorageConfig.MKFS_FORCE_FLAGS` 取；只支持 ext4 / xfs，别的值在加载配置时报错；见 step_06 常见坑（2026-12-29） |
| 节点命令里出现控制机本地路径 | 节点侧目录写成了不带 `/` 的占位符（`${work_dir}/x`），被当相对路径拼上项目根目录 | 占位符在 isabs 判断之前展开，解析不了就加载期报错（原则19）；见"test_packages 目录配置" |
| RDMA 带宽测试耗时是预期的两倍 | `post_check()` 里又调了一次 `execute()` | post_check 只做只读校验，不重跑 execute；见 step_0c 常见坑 2 |
| 200G 网卡做 RDMA 带宽测试，全部判为不达标 | 没配 `theoretical_bandwidth_gbps`，默认按 400 Gbps 判定 | 阈值必须与被测网卡线速一致；不配 compute 段默认 400、配了不填默认 100；见 step_0c |
| 报告/JSON 里出现 `TestPhase.ROUND_1`、`CheckStatus.PASSED` | 纯 `Enum` 被 `str()` | 枚举进字典/报告统一用 `.value`；见 step_0c 常见坑 3 |
| `--new-cli` 下步骤分类全是 CUSTOM 或被归成 SYSTEM | `get_step_category` 前缀匹配吃掉长 ID，且步骤 ID 没归一化（`"06"` vs `"step_6"`） | 查表前归一化 ID、按完整键匹配；见"模块化执行框架" |
| 步骤连不上节点，日志却报"无GPU，跳过测试 / 后置检查失败" | 部署用户≠登录用户且没跑过 step 0d，步骤直连部署用户被拒；探测代码把"连接失败"当成"输出为空"；原因没进部署日志 | 建连失败≠命令输出为空，推断类代码先 `_assert_connected`；失败原因、所用用户、处理办法落日志（原则22）；见"认证参数流转"常见坑 2 |
| 断线重连后报"无法加载私钥文件 /root/.ssh/id_rsa：不支持的密钥类型"；或节点 `private_key` 写了路径却不影响用哪把钥匙 | 节点 private_key 本是跳板机上的路径，被一边当成控制机路径加载、另一边直接丢弃只靠自动探测；平时靠连通性检查预热的那条缓存连接掩盖 | PROXY 下节点 private_key 是跳板机路径，连上跳板机后取回本地副本再认证；取不到告警回退自动探测；见"认证参数流转"常见坑 3 |
| 节点 `command not found: unzip`，测试工具包解压失败 | 节点没装 unzip（step 01 才装），只跑测试步骤的集群没走到那一步 | step 25/41/44/45 解压依赖节点上的 unzip；只跑测试的节点先 `apt-get install -y unzip` |
| step 42 配对测试全部"成功" | `_run_test_on_host` 末尾写死 `success: True` | 步骤成败由各分项结果汇总结算；见"性能测试步骤"常见坑 1 |
| 目标 CUDA 13.0、节点上装的是 13.1，step 24 仍然跳过安装 | 只比较主版本号 | 按主版本.次版本比较，修补版本号不参与；见 step_24 常见坑 |
| NCCL 结果表换一个原语就读错数 | 按固定列号取值，而表头的列数和段落顺序随版本、原语变化 | 列的含义从表头读，样本用节点上的真实日志；见"性能测试步骤"常见坑 2 |
| 自动安装一个小工具，却卸掉了别的软件包 | 直接执行 `apt install`，没有先看安装方案 | 安装前先模拟，方案里有卸载项就拒绝；见"性能测试步骤"常见坑 3 |
| 以普通用户跑测试，报"上传失败"或目录不存在 | 测试目录建不出来（没权限），后面的步骤接连失败，真正的原因被盖住 | 建目录这一步就核对结果并说明原因（`_ensure_remote_dirs`）；见"性能测试步骤" |
| [35] kdump-tools 装上了、服务也显示启动成功，内核崩溃后 `/var/crash` 里却没有 vmcore | `makedumpfile` 只是 kdump-tools 的推荐安装项，apt 没带上它；服务照样"启动成功"，只是写不出转储（aicloud-platform 在 A100 集群上实测转储 0 字节） | 装完逐个核对软件包；一个包都不能少；见 step_35 常见坑 1 |
| [35] 配置成功、重启后也没有生效 | Ubuntu 只在内存不超过 2048 GB 且 `/var` 剩余空间大于 5 倍内存时才启用 kdump，`USE_KDUMP` 是 0；或内核参数里有 crashkernel 但预留为 0（DGX 出厂镜像的 `crashkernel=1G-:0M`） | 启用与否写明 (`USE_KDUMP=1`)，生效看运行态（实际预留的字节数、抓取内核是否加载），不看启动参数的字样；见 step_35 常见坑 2、3 |

## 目录结构

```
gpu-cluster-deploy/
├── src/
│   ├── main.py              # 入口 + GPUDeploy 编排器（run_phase 按 --step/--phase/全量三种模式分流；run() 收尾自动打印批量执行汇总）
│   ├── config_loader.py     # YAML → ClusterConfig 解析（node_batch 展开、角色补全在此）
│   ├── ssh_manager.py       # SSH连接池 + 跳板机管理（认证默认值的中枢）
│   ├── batch_executor.py    # 批量执行器 (SSH/pdsh)。BatchExecutor.execute 是所有批次的唯一分发点，
│   │                        #   内含运行级统计（累计/分步骤/失败留样）——统计挂在实例上，
│   │                        #   跨步骤累计依赖"整个 run 共用一个 BatchExecutor"，自建实例（deployment/
│   │                        #   step_adapter）的批次不计入 main.py 收尾汇总
│   ├── package_manager.py   # apt/yum 包管理
│   ├── cli/  deployment/    # CLI 与部署辅助
│   ├── models/
│   │   ├── cluster.py       # 静态配置: ClusterConfig, NodeConfig, NFSConfig, 角色判定属性...
│   │   └── node.py          # 运行时状态: NodeInfo, ClusterInfo
│   ├── steps/
│   │   ├── base.py          # BaseStep 基类（run/pre_check/is_configured/post_check 生命周期）
│   │   ├── step_*.py        # 40+ 部署步骤（00~0f 基础 / 1~19 系统 / 20~28 GPU / 29~34 高级 / 40~45 测试）
│   │   └── step_final_verification.py  # 99 最终验证
│   ├── network/             # 连通性/设备发现/RDMA测试/step 00 设备检查/IPResolver 等 11 个模块。
│   │                        #   nic_mapper、nic_renamer（机制错误，见 step 26 常见坑 1）和 ibdev_parser（无调用方）已删除
│   └── utils/               # logger（含进度/HTML报告）、hosts_parser
└── config/
    ├── cluster-*.yaml       # 每个集群一份（shunfeng-test / xihu / sailisi / kairui...）
    └── versions.yaml        # 版本集中管理（驱动/CUDA/NCCL/本地deb路径）
```

## 核心数据流

```
cluster.yaml → ConfigLoader → ClusterConfig
                                  │
                    ┌─────────────┼──────────────┐
                    ▼             ▼              ▼
              SSHManager    BatchExecutor    GPUDeploy
              (连接池)      (批量执行)       (步骤编排)
                    │             │              │
                    └──────┬──────┘              │
                           ▼                     ▼
                      BaseStep ←──── 30+ 具体步骤类
                    (execute_on_host)
                           │
                           ▼
                    SSHConnection (paramiko)
```

> **改动影响面判断**: ConfigLoader/ClusterConfig 是只读配置源，几乎不影响；SSHManager 是共享基础设施，改动需考虑所有步骤；BaseStep 是步骤基类，改动影响所有步骤；单个 step_\* 改动仅影响自身。

## 运行模式

**核心约定：DIRECT 模式下本机就是"跳板机"**

| 模式 | 触发条件 | 跳板机 | SSH路径 |
|------|----------|--------|---------|
| PROXY | 有 jumphost | 远程跳板机 | 本机 → 跳板机 → 内部节点 |
| DIRECT | 无 jumphost | **本机即跳板机** | 本机 → 内部节点直连 |

这意味着：
- 免密配置的源密钥统一从"跳板机"获取：PROXY 从远程跳板机，DIRECT 从本机
- 所有节点共享同一份密钥对，实现节点间免密互访
- 代码中涉及"跳板机"的逻辑，DIRECT 模式下应映射到本机

> **真实拓扑提醒**: PROXY 模式下跳板机可能同时就是集群节点之一（如 shunfeng-test 集群：公网 27.190.15.191:222 即内网节点 192.168.0.20）。跳板机 SSH 到"自己这个节点"是正常路径（ssh 自身内网 IP），无需特殊处理；但排查连通性/认证问题时记住这两条路径指向同一台机器。

> **常见坑**: 无 `jumphost` 的配置（DIRECT 模式）曾在校验阶段报 `"跳转服务器配置缺失"` 直接退出，DIRECT 模式实际不可用——`validate()` 沿用了"必有跳板机"时代的强制校验项，而 ssh_manager/main.py/step_0d/step_09 均已按"DIRECT 合法"实现，唯独校验没跟上。修复原则：校验逻辑必须与运行时支持的模式集对齐，"jumphost 缺失"正是 DIRECT 模式的判定条件而非错误；已改为仅在 jumphost 存在时校验 host 字段（2026-10-10）。

## 认证参数流转

认证有三层解析，依次回退，**后一层依赖前一层的输出**：

```
① SSHManager 默认值 (ssh_manager.py __init__)
   _default_username    = jumphost_config.username (PROXY) / "ubuntu" (DIRECT)
   _default_password   = jumphost_config.password
   _default_private_key = jumphost_config.private_key (本机key)
                          → 连接跳板机后被覆盖为跳板机私钥本地临时副本
                          → 0d 执行后更新为最终源密钥（配置显式 private_key 或跳板机同名下载的密钥）

② get_connection / execute_on_host 回退 (ssh_manager.py)
   if username is None    → _default_username
   if password is None    → _default_password
   if private_key is None AND password is None  → _default_private_key
   # ↑ 有密码时不覆盖 private_key，避免密钥认证抢占密码认证
   调用方传了 private_key（节点配置的值）:
     PROXY → 它是跳板机上的路径：连上跳板机后经 SFTP 取回本地副本再认证（_loadable_private_key）
             取不到 → 告警，退回 _default_private_key
     DIRECT → 本机路径，原样使用

③ BaseStep.execute_on_host (base.py)
   username:
     use_login_user=True  → node.username
     use_login_user=False → deploy_user        ← 部署用户≠登录用户时直接以它登录，前提是 0d 已配好免密
   auth:
     use_login_user 或 deploy_user==login_user → node.password + node.private_key
     否则 → private_key=None (依赖 step_0d 已配置的免密 / 自动探测的跳板机私钥)
   连不上 → stderr="无法建立SSH连接: <原因>"，探测类代码先过 _assert_connected() 再读输出
```

> **常见坑**: 节点配了 password 但没配 private_key → password 传入后 private_key 保持 None → 不会触发默认私钥覆盖 → 走密码认证 ✓。但如果 password 也没配 → private_key 被默认值覆盖 → 走密钥认证，可能失败。

> **常见坑 2（2026-12-11，xihu-h200：步骤连不上节点，日志却报"无GPU，跳过测试 / 后置检查失败"）**: 配置 `deploy_user: root`、节点登录用户 `ubuntu`，只跑 `--step 41`（没跑过 0d）。测试步骤走 `use_login_user=False`，直接以 `root` 连节点、不带登录密钥，而 root 的 authorized_keys 是空的 → 认证失败。日志完全指不到这里：`_get_gpu_count` 把"连接失败"当"输出为空"处理返回 0 → "无GPU，跳过测试" → 整步 SKIPPED → post_check 失败 → "后置检查失败"；paramiko 的 `Authentication failed` 只打在控制台，没进部署日志；连通性检查只验登录用户，"1/1 节点可达"不代表部署用户能登录。修复原则：
> - **建连失败的返回值 ≠ 命令输出为空**。探测类代码（数 GPU、看文件在不在）拿到结果先调 `BaseStep._assert_connected()`，连不上就让步骤带着原因失败。
> - 建连失败必须进部署日志，写清用的哪个用户、哪把钥匙、原因、怎么办（`SSHManager._not_connected_stderr()` 把原因带进 `SSHResult.stderr`，`BaseStep._describe_connect_failure()` 加上下文和处理建议）。
> - `deploy_user` ≠ 登录用户的前提是 step 0d 已经给部署用户配好免密。只跑测试步骤的集群，把 `deploy_user` 设成登录用户即可。

> **常见坑 3（节点的 private_key 写了跳板机路径，却从来没有被真正使用）**: 节点配置的 `auth_template.private_key`（如 `/root/.ssh/id_rsa`）指的是跳板机上、各节点信任的那把私钥。但 `BaseStep` 曾把它直接交给 SSHManager 当**控制机**路径加载，`BatchExecutor._get_node_auth` 则在 PROXY 模式下直接丢弃它、只靠自动探测（跳板机 `.ssh` 下按 `id_rsa → id_ed25519 → …` 取第一个）。后果有两个：① 配置写的路径不影响用哪把钥匙，跳板机上有多把钥匙时只能碰运气；② 缓存连接断开后 `BaseStep` 这条路重连必失败，报 `无法加载私钥文件 /root/.ssh/id_rsa：不支持的密钥类型`——平时不报错，只是因为连通性检查已经用自动探测的私钥建好了 `user@host` 连接，后面全部命中缓存。修复原则：
> - PROXY 模式下节点 `private_key` 的语义是"跳板机上的路径"。SSHManager 在连上跳板机之后经 SFTP 取回本地副本再认证（`_loadable_private_key` → `_jumphost_private_key`），`~` 按跳板机登录用户的家目录展开；DIRECT 模式下它就是本机路径。使用说明见 `config/README.md`。
> - 取不到这个文件时既不能静默也不能直接失败：告警后退回自动探测到的跳板机私钥（存量配置里写的路径未必和跳板机上的文件对得上，那些集群原本就靠自动探测在跑）。
> - 本机密钥（登录跳板机用的私钥、已取回的副本）不再二次解析；断开时删除副本并清空登记，否则重连后会拿到已经不存在的路径。
> - 报错先分清"文件不存在"和"格式不对"：`_load_private_key` 对不存在的文件单独报 `私钥文件不存在`。

## 步骤编排 (main.py)

```
Phase 0: 设备检查  [00]
Phase 1: 初始化    [0d→0e→0f→0g→09→01]  ← 0d完成后才有免密，后续步骤依赖此；0f DNS在01安装依赖前配置
Phase 2: 系统检查  [0a,0b,0c,02,02b,03,04]
Phase 3: 系统配置  [05,06,07,08,15,16,17,18,19,35,12,13]
Phase 4: 用户权限  [10]
Phase 5: GPU驱动   [20-28]
Phase 6: 高级配置  [29,30,34]
Phase 7: 验证      [99]
Phase 8: 性能测试  [40-46]     ← 不在完整部署里，只响应 --phase 8
Phase 9: 输出报告  [47]        ← 不在完整部署里，只响应 --phase 9
```

> **依赖关系**: Phase 1 的 0d 是分水岭——0d 之前用密码/本机密钥连节点，0d 之后节点间免密互访。0f DNS 必须在 01 安装依赖之前，否则 apt 等包下载可能失败。

> **--step 的 ID 校验 (2026-12-01)**: `--step` 传的 ID 不在 `STEP_MAP` 里时，main.py 在进 SSH 之前就报错并列出可用 ID。此前不认识的 ID 被静默跳过并报"部署成功"（run.sh 的 `--step 0` 就是这样空转了很久）。`STEP_MAP` 由 `ALL_STEPS` 生成——新步骤没进 `ALL_STEPS` 就等于不存在。每个步骤都能用 `--step` 单独执行，不论它是否属于某个 phase。

> **--step 的阶段登记 (2026-12-22)**: 用 `--step` 指定步骤时，main.py 先开一个"指定步骤执行"阶段（编号 `GPUClusterDeploy.EXPLICIT_STEPS_PHASE` = 10：0 到 9 都是实际阶段——完整部署用 0 到 7，性能测试是 8，输出报告是 9），步骤跑完后收尾。此前这种方式不开阶段：日志器每一步都告警"没有关联的阶段"，步骤的登记也被丢弃，进度报告和 HTML 报告里查不到这次跑了什么。不属于任何 phase 的步骤全部走这条路径。

> **阶段 8、9 (2026-12-29)**: 性能测试（40 到 46）归入阶段 8，输出报告（47）归入阶段 9，用 `--phase 8`、`--phase 9` 执行。完整部署仍然只跑 `range(0, 7)` 再加 99，这两个阶段不会被默认流程带上：性能测试一次要几十分钟、会把 GPU 跑满，只能由人显式发起。同一次调整里，0a / 0b / 0c 归入阶段 2 的最前面，12 / 13 从阶段 4 移到阶段 3 的末尾（它们之间以及与其它步骤的先后次序没有变化）。有一点后果：0c 进入完整部署后，RDMA 带宽测试发生在安装 Mellanox 驱动（阶段 5 的 20）之前，测的是节点上现有驱动栈的结果。阶段里步骤的排列只定义在 `phase_steps` 一张表里，名称在 `PHASE_NAMES`，`tests/test_test_steps.py::TestPhaseLayout` 把排列固定下来。

## step_00 设备一致性检查 (step_0_device_check.py)

只读检查，不向节点写任何东西（fix_suggestions 生成的修复命令只是报告文本，不执行）。逐节点发现 RDMA / 以太网 / GPU / NVMe 设备后做三类比对：

```
MISSING   多数节点都有的设备，个别节点没有
EXTRA     个别节点多出的设备
MISMATCH  节点内设备编号不连续——只报"相邻两个现有编号之间恰好缺一个"的缺口

配置: cluster.yaml 的 network.device_consistency_check
      (enabled / check_items / check_rdma|ethernet|gpu|nvme / tolerance_level)
      不配 = 全部检查 + strict；写了这几个以外的字段在加载配置时报错
容忍级别: strict   任何差异都失败
          moderate 有设备缺失或编号异常就失败，仅"个别节点多出设备"不失败
          lenient  从不因设备差异失败，只告警
          各节点 GPU 数量不一致一律失败，不受容忍级别影响
```

> **常见坑 1（步骤从未真正执行过）**: run.sh 写的是 `--step 0`，步骤 ID 实际是 `00`，main.py 对不认识的 ID 静默跳过并报"部署成功"。即使改成 `--step 00` 也跑不起来：`is_configured()` 两个分支都返回 True——把"一次性检查、没有持久状态"当成了"已配置"，被 `skip_if_configured` 整步跳过。修复原则：只读检查步骤必须设 `skip_if_configured = False`（同 step 44）；`is_configured` 的 True 只表示"目标已达成/明确无需动作"（原则10）；main.py 在进 SSH 之前校验步骤 ID（2026-12-01）。

> **常见坑 2（健康集群被判 inconsistent）**: 某集群 3 台节点各报一个 `rdma_sequence 设备序列不连续，缺失索引: [8]`，默认 strict 下步骤失败。根因：编号连续性检查按"从最小编号起连续 len 个"判断，节点是 8 张 rail 卡 `mlx5_00~07` 加一张单独编号的 `mlx5_14`，被当成缺了 8 号卡。修复原则：编号检查只报"夹在两个现有编号之间的单格缺口"（固定命名下掉一张卡的特征，如 rail 命名缺 `mlx5_4`）；相隔较远的零散编号属于另一套编号，不算缺卡；相邻缺两张以上由跨节点 MISSING 比对负责。靠放宽 tolerance_level 救不了这种误报——moderate 下 mismatch 超过 2 个直接升 CRITICAL（2026-12-01）。

> **常见坑 3（判了失败不给原因）**: 差异明细只放进 `StepResult.warnings/errors`，从不进日志，现场只看到"部署失败"。修复原则：检查类步骤的每条差异和告警必须落日志。另："各节点 GPU 数量不一致"曾只进 `errors` 不影响判定（步骤仍返回成功），现一律判失败（2026-12-01）。

> **常见坑 4（健康节点报"GPU 没有有效的NUMA节点"）**: nvidia-smi 给的 PCI 地址是 16 位 domain 加大写（`00000000:2A:00.0`），sysfs 设备目录是 4 位 domain 加小写（`0000:2a:00.0`），直接拼路径读 numa_node 必然失败、全部 -1。修复原则：nvidia-smi 的 PCI 地址先经 `normalize_pci_address` 归一（4 位 domain、小写、不带 domain 的短形态补 0000）再拼 sysfs 路径；与 aicloud-platform 的 net_facts 做法一致，那边踩过同一个坑（2026-12-01）。

> **常见坑 5（健康节点报"GPU 没有NVLink连接"）**: 旧实现逐卡跑 `nvlink --status` 并匹配 `Link 0: 25 GB/s to GPU N`，而该命令的实际输出是 `Link N: 26.562 GB/s`，不带对端，从来没有匹配成功过。修复原则：GPU 之间的 NVLink 对端关系取自 `nvidia-smi topo -m` 矩阵（单元格 NV#；表头带 ANSI 转义和 NIC 列，按列位置取 GPU 列），每节点一条命令；矩阵读不出时用 `nvlink --status` 数激活链路兜底；只有"部分 GPU 没有 NVLink"才告警，整机没有是 PCIe 卡机型的正常形态（2026-12-01）。

> **性能**: RDMA 设备的 NUMA 归属、NVLink 矩阵每节点各查一次。旧实现每块 GPU 都重查一遍全部 RDMA 设备，单节点约 160 条命令；修后 GPU 拓扑部分 3 台约 20 秒，step 00 整体（3 台）实测约 96 秒，其余时间花在 device_discovery 逐设备、逐网口的串行查询上。

> **step 00 在节点上只做查询**: 全部命令以登录用户执行、不经过 sudo，分成三类——框架在每一步之前自带的连通性检查（`echo 'connectivity_check'`）、读取 `/sys` 下设备信息的 `ls` / `cat` / `readlink`、以及 `nvidia-smi` 的查询（`--query-gpu`、`topo -m`、`nvlink --status`）。修复建议只是报告文字，不执行。SSH 登录本身会记入节点的登录日志；日志和报告文件写在控制机上（2026-12-29 核对代码）。

## step_0a 节点连通性测试 (step_0a_connectivity_test.py)

只回答一个问题：后续步骤用来登录节点的身份能不能登上每一台节点。节点上只执行 `echo 'connectivity_ok=yes' && hostname && id -un`，不写文件、不装软件、不使用 sudo。它是阶段 2（系统检查）的第一步，也可以用 `--step 0a` 单独执行。

```
每台节点:
  以登录用户探测一次；部署用户 ≠ 登录用户时再以部署用户探测一次
  （后面的步骤都是以部署用户登录的，登录用户能连不代表部署用户也能，见"认证参数流转"常见坑 2）
  成功 = 原样看到标记行（== 精确比较）；建连失败（exit_code=-1）和"命令执行了但没有输出"分开报告原因
  任何一台登录不上 → 整步 FAILED；只读检查没有"已配置"状态，每次都执行（skip_if_configured = False）
```

## step_0b / step_0c 网络检查与 RDMA 带宽测试 (network/)

```
step_0b 网络连通性检查:  节点间两两 ping + DNS + HTTP；永不阻断部署；报告落 reports/network_check_*.md
step_0c RDMA 带宽测试:   节点状态检查 → 只选速度最快的 RoCE 网卡 → RoCE ping → 三轮 ib_write_bw
                         (相邻配对 / 错位配对 / 异常定位；round1 全部正常则跳过 round2)
                         会在节点上起 ib_write_bw 进程，不属于只读操作

step_0c 的设备选择 (rdma_detector.select_roce_devices):
  一条命令读出全部设备的全部端口：link_layer / 速率 / 端口状态
  速率以 ibstat 为主源（直接给数字，含 Active 态语义），读不到才退回 sysfs 的 rate 文本
  多端口设备取速率最高的 RoCE 口（与 aicloud-platform 的 net_facts 一致）
  link_layer=Ethernet 即 RoCE；按速率分组，只测最快的一组，其余列为"未纳入"
  同时报告数量最多的一类及其数量（最快的一类不一定数量最多）
  没有 RoCE 设备（纯 IB 集群）或速率读不到时退回"全部设备都测"——不能把设备筛没
  sysfs rate 文本格式随内核而异: "200 Gb/sec (4X HDR)" / "400 GbE (4X NDR)" / "Max: …;Active: …"
  有 Max 行取 Max（网卡自身能力，不随链路 up/down 变化）

判定阈值: network.compute.theoretical_bandwidth_gbps（main.py 的 --step 0c 固定测 compute 网络）
  不配 compute 段 → 默认 400；配了 compute 段但不填这一项 → 加载器默认 100
  两个默认值不一致，网卡不是 400G 时必须显式填，否则整批判为不达标
```

> **常见坑 1（step_0c 从未注册）**: `NetworkRDMATest` 被 import、README 也列了 0c，但不在 `ALL_STEPS` 里，`--step 0c` 静默空转并报"部署成功"。修复原则：新步骤必须进 `ALL_STEPS`，`STEP_MAP` 由它生成（2026-12-01 已注册；2026-12-29 起归入阶段 2）。

> **常见坑 2（整套带宽测试跑两遍）**: `post_check()` 里又调了一次 `execute()`，而 `BaseStep.run` 在执行成功后会调用 `post_check`，测试耗时翻倍且第二次的偶发失败会让步骤判失败。修复原则：`post_check` 只做只读校验，不得重跑 `execute()`（2026-12-01）。

> **常见坑 3（报告里出现 `TestPhase.ROUND_1` / `CheckStatus.PASSED`）**: 这些枚举是纯 `Enum`，`to_dict()` 里用 `str(x)` 得到 `类名.成员名`；同文件另一些 `to_dict` 用的是 `.value`，下游 CLI 按 `"normal"` 这类字符串比较。修复原则：枚举进字典/报告统一用 `.value`（或像 `RDMADeviceType` 那样给枚举加 `__str__` 返回 value）（2026-12-01）。

## step_0d SSH免密流程 (step_0d_ssh_key.py)

```
_get_ssh_users 优先级: ssh_key.users > deploy_user > 报错

execute(hosts):
  0. 验证每个host有login_user
  1. _create_deploy_user_if_needed (deploy_user ≠ login_user时创建)
  2. _get_ssh_users → 需要配置免密的用户列表
  2.5. 获取源密钥对（源密钥落地的文件名跟随密钥类型，如 ed25519 → id_ed25519，不硬编码 id_rsa）:
       ① _get_configured_keypair(): 配置显式写的 private_key（控制机可读，PROXY 时
          jumphost.auth.private_key 优先）→ 全集群沿用，不生成任何新密钥对，
          并更新 ssh_manager._default_private_key（后续连接与它配对）
       ② PROXY → _get_jumphost_keypair(): 跳板机同名探测（已下载的 > id_ed25519 > id_rsa），
          全都没有 → 生成 ed25519；pub/priv 同名配对后下载本地更新 _default
       ③ DIRECT → _get_local_keypair(): 从本机~/.ssh/读取 (id_ed25519 优先)
       ④ ①②③ 都失败 → 每个节点 ssh-keygen 生成 (ed25519)
  3. 配置密钥:
       有源密钥 → 复用源密钥对写入所有节点 (不重新生成)
       无源密钥 → 每个节点 ssh-keygen 生成
  4. 收集公钥:
       有源密钥 → 跳过 (所有节点密钥相同)
       无源密钥 → 从每个节点收集
  5. 分发公钥 → authorized_keys (临时文件→合并已有条目→去重→正式文件，不覆盖重建)
  6. 配置 SSH 客户端 (StrictHostKeyChecking no)
  7. 配置 sshd (ClientAliveInterval 等)
```

> **源密钥方法**: `_get_configured_keypair()`（配置显式指定，最高优先级）、`_get_jumphost_keypair()` (PROXY) 和 `_get_local_keypair()` (DIRECT) 返回统一格式 `(pubkey, private_key_path)`，后续逻辑无需区分来源。

> **常见坑 (2026-10-13)**: 配置 `jumphost.auth.private_key` 指向交付密钥 id_ed25519_h800，日志却报"[跳板机] 未找到密钥，生成新密钥对"，节点最终拿到**错配对**（公钥=跳板机新生成的 rsa，私钥=临时下载的 id_ed25519，都存成 id_rsa）——根因：源密钥探测只看跳板机 `~/.ssh/id_rsa.pub`，其它名字一律当"没有"；两条密钥探测路径（ssh_manager._detect 优先 id_rsa、step_0d 只认 id_rsa.pub）各自选钥匙；authorized_keys 全量重建还冲掉了节点原有信任条目。修复原则: ① 显式配置的密钥字段必须被消费——用户写的 private_key 就是源密钥，"探测不到"不成立；② 节点密钥文件名必须跟随类型（id_ed25519），所有 is_configured/09/最终验证同步感知，只认 id_rsa 的检查会把 ed25519 集群误判"未配置"；③ pub/priv 同名配对是硬不变量；④ authorized_keys 合并写入，绝不覆盖重建（重建会把工具自身下次连接依赖的信任也清掉）。

> **关键牵连**: PROXY模式下如果跳板机没有预存密钥，`_get_jumphost_keypair()` 会生成新密钥并手动下载私钥到本地，同时更新 `ssh_manager._default_private_key`。这确保后续所有步骤连接节点时使用正确的私钥。

## 节点联网代理 node_proxy（step_0g_node_proxy.py + base.py smart_download）

节点**自己发起**的联网只有两类，代理就只覆盖这两处（大文件由控制机下载分发，不占节点网络）：

| 场景 | 消费点 | 机制 |
|------|--------|------|
| 各步骤的 apt-get（step 1/4/6/20/23/30/34） | step_0g | 写 `/etc/apt/apt.conf.d/95proxy`（对节点上手动 apt 也生效） |
| 节点上 wget/curl 在线下载（step 23 fabricmanager deb、cuda-keyring） | `BaseStep.smart_download` | 下载脚本内 `export http_proxy/https_proxy/no_proxy`（wget/curl 都认） |

```
配置（cluster.yaml 顶层，可选，不配 = 节点直连，行为与原来完全一致）:
  node_proxy:
    address: "http://<代理IP>:<端口>"        # 直接填长期有效的代理（常用形态）
    no_proxy: "localhost,127.0.0.1,10.100.0.0/16,.svc,.cluster.local"

设计要点:
  1. 工具是 address 的纯消费者：不安装、不管理代理服务本身，
     更不会动跳板机（k8s管理节点）——想用跳板机当代理需用户手动部署（如 squid）
  2. address 单字段，http:// 代理同时承载 https（CONNECT 隧道）
  3. no_proxy 必须含集群网段——防止节点间/k8s 内部通信被引进代理
  4. apt 不吃环境变量代理（sudo 会洗掉 env），必须走 apt.conf.d 文件；
     wget/curl 正相反，环境变量注入即可，两类场景机制不可互换
  5. step_0g 幂等：只写自己的 95proxy 文件，不碰 apt 其他配置；地址已在则不重写
  6. 注册在 phase 1（0f 之后、01 依赖安装之前），也支持 --step 0g 单独跑
```

> **代理来源约定**: 用户一般直接提供长期有效的联网代理，`address` 填那个地址即可（cluster.yaml 注释里有"当前使用来源"备注栏，交接时能看出代理是谁提供的）。跳板机当代理是备选方案——需用户手动在跳板机部署（squid 等），工具绝不自动在跳板机上装服务；且要注意跳板机重装/重启时代理会丢，长期可用性不如独立代理。

## step_09 hosts绑定 + 节点间免密 (step_9_hostname_hosts.py)

```
hosts条目来源:
  1. config.nodes 中所有节点的 {ip} {hostname}
  2. DIRECT 模式下添加控制机（本机）到 hosts（本机IP不在节点列表时）
  3. PROXY 模式下不添加 jumphost 到 /etc/hosts（节点通过IP连接跳板机，无需解析主机名）

每节点执行:
  1. hostnamectl set-hostname
  2. 移除 127.0.1.1 条目
  3. PROXY 模式清理旧版 jumphost 残留条目（sed 按IP/hostname 删除）
  4. 清理所有待添加条目的旧记录（支持节点改名场景）
  5. 逐条添加 hosts 条目（bash -c 'echo "..." >> /etc/hosts', sudo=True）
  6. 验证所有条目已写入

节点间互相免密 (_setup_cross_ssh):
  1. 每个节点确保部署用户有 SSH 密钥对（已有任意类型则复用，否则生成 ed25519；密钥文件名不硬编码）
  2. 收集所有节点公钥
  3. 去重后分发到每个节点的 authorized_keys（grep -qF 精确匹配去重）
  4. 配置 SSH 客户端 StrictHostKeyChecking no
  5. 验证：每个节点 SSH 到另一个节点用主机名免密登录

is_configured 检查项:
  1. hostname 匹配
  2. /etc/hosts 包含所有节点条目
  3. PROXY 模式下 /etc/hosts 不含 jumphost 残留
  4. authorized_keys 非空 + 私钥存在 + SSH 免密抽检
```

> **牵连**: NFS/时间同步等引用跳板机hostname的场景依赖此步骤的hosts绑定。PROXY模式不添加jumphost到hosts，节点通过IP直接访问跳板机。

> **常见坑**: `is_configured()` 中的 echo 标记必须用无歧义词（如 `yes`/`no`）并精确匹配。用 `found`/`not_found` 会导致 `"found" in "not_found"` 为 True，子串匹配误判，跳过应执行的步骤。

## step_06 磁盘挂载 (step_6_disk_mount.py)

```
存储类型（RAID 级别只定义在 StorageConfig.RAID_LEVELS，步骤取 storage.raid_level）:
  single → _mount_single_disk: 检查设备 → 卸载现有挂载 → 条件格式化 → fstab → mount
  raid0/raid1/raid5/raid10 → _mount_raid: 各级别的创建、格式化、挂载流程相同，完整流程如下

_mount_raid 完整流程:
  1. 检查所有设备存在
  2. _install_mdadm: 自动安装 mdadm（如未安装）
  3. 检查现有 RAID 是否匹配配置（级别+成员数）
     匹配且 format_disk=false → 直接使用
     不匹配或 format_disk=true → 重建
  4. 停止旧 RAID → 逐块做独占打开预检(_check_device_claimable，打不开就中止，一块盘都不动)
     → 卸载成员设备挂载(_unmount_device_partitions) → 清除分区表(_wipe_devices)
  5. mdadm --create --run（立即启动不等同步）
  6. mdadm --detail --scan > /etc/mdadm/mdadm.conf（覆盖，不追加）
  7. update-initramfs -u（确保重启后RAID自动装配）
  8. 条件格式化 mkfs（ext4 用 -F 强制覆盖，xfs 用 -f）
  9. 清理旧 fstab 条目 → 写入新 fstab 条目（UUID）
  10. mount -a → df -h 验证

_unmount_device_partitions:
  lsblk -ln -o NAME,MOUNTPOINT → 逐分区 umount + 清理 fstab

_wipe_devices (对每个设备):
  mdadm --zero-superblock → wipefs -a → sfdisk --delete → dd bs=1M count=10 → wipefs -a → partprobe

is_configured 检查项:
  RAID模式: RAID设备存在 + 级别匹配 + 成员数匹配 + 状态正常(clean/active)
  所有模式: mountpoint -q + fstab 条目存在
```

> **常见坑**: 节点上的 nvme 设备已有分区（如 nvme0n1p1 挂载在 /home/nvme01），必须先卸载并清除分区表才能创建 RAID。`_wipe_devices` 用 dd 清零分区表头部，确保 mdadm --create 不会因残留签名失败。

> **常见坑**: `mdadm --detail --scan >> mdadm.conf`（追加）会导致重复条目，每次运行都多一份。改为 `>` 覆盖写入。

> **配置兼容**: `node_batch.storage` 和 `node_batch.storage_template` 两种写法都能被 ConfigLoader 正确解析。

> **常见坑 (2026-12-01)：批量配置漏写 format_disk 等于同意清盘**: `nodes[].storage` 不写 `format_disk` 时默认 False，但 ConfigLoader 对 `node_batch.storage_template` 默认的是 True——和数据类、另一条路径、文档里写的"默认 false"全部相反。用批量配置的集群只要漏写这一项，step 06 就会按格式化执行（现有配置都显式写了，尚未实际触发）。修复原则：破坏性开关的默认值在所有配置路径上必须一致且取安全的一侧；新增一条加载配置层面的回归测试（`test_format_disk_default_in_storage_template`）——此前只测了数据类默认值和 `nodes[]`，这个 True 一直没被测到（原则14 的延伸：守卫的默认值和守卫本身同样重要）。

> **常见坑 (2026-12-01)：`StorageConfig` 的校验形同虚设**: ConfigLoader 把 `storage.type` 存成字符串，而模型里的 `_validate()` 和 `to_dict()` 按 `StorageType` 枚举比较——`"raid10" in (StorageType.RAID1, StorageType.RAID10)` 恒为 False，所以 `validate()` 对真实配置从不报错（raid10 只给 2 块盘也能通过）；`to_dict()` 则直接抛 `'str' object has no attribute 'value'`。step 06 自己按 `.value` 字符串比较，部署路径不受影响。修复原则：模型字段如果是"加载器给字符串、手工构造给枚举"的混合形态，比较和序列化两种都要兼容，或让加载器统一给枚举。`to_dict()` 已修。`_validate()` 同日修好：兼容字符串和枚举两种类型，未知类型直接报错；同时发现 `validate()` 只在"逐个写 nodes[]"的分支里调用它，批量节点（共享 storage_template）的存储配置从来没被校验过——现在两种写法都查，按内容去重、同一种错误只报一次。修好后对 14 份现有集群配置（25 个带存储的节点）只读核对，全部通过。配套回归测试 `tests/test_batch_config.py::TestStorageValidation`。

> **常见坑 (2026-12-29)：节点上的 RAID10 被当成配置里的 RAID1**: 配置从 `raid10` 改成 `raid1`、成员盘不变（4 块）时，`is_configured()` 报"已正确挂载"、重跑被跳过；`format_disk=false` 时 `_mount_raid` 也报"已存在且配置正确，直接使用"。根因：两处都用子串判断级别，`"Raid Level : raid1"` 是 `"Raid Level : raid10"` 的一部分（原则 6 的同一类问题，出在 `mdadm --detail` 的输出上）。修复原则：解析 `mdadm --detail` 统一经 `_raid_field` 按整行精确取值；步骤里不再逐处罗列 RAID 类型清单——级别只定义在 `StorageConfig`（`StorageType` / `MIN_DEVICES` / `RAID_LEVELS`），步骤取 `storage.raid_level`，`TestStorageValidation.test_raid_tables_cover_every_type` 核对三张表一致。这次是随新增 RAID0 / RAID5 一起改的：此前执行、已配置检查、后置检查三处各写了一份 `1 if raid1 else 10`，加一个级别要同时改对三处。回归测试 `tests/test_disk_mount_step.py`。

> **常见坑 (2026-12-29，sailisi-zg3 节点 100.125.0.72)：`mdadm --create` 报 busy，而一切查得到的检查都是干净的**: `/dev/nvme1n1` 上原有 XFS 挂在 `/data1`，`umount` 报 busy 后用 `umount -l` 摘掉。此后 `lsblk`、`/sys/block/*/holders`、所有挂载命名空间的挂载表、`fuser -m` 以及全部进程的 fd / cwd / mmap 里都查不到占用，`mdadm --create` 却打不开它。根因：`/data1` 是本机的 NFS 导出目录，内核的 nfsd 持有这个挂载；惰性卸载只是把挂载点从挂载表里摘掉，持有者还在，文件系统无法释放，块设备就一直是独占状态。这类引用属于内核线程，所有面向进程的检查都看不到。修复原则：(1) 判断"盘能不能交给 mdadm"以**能否独占打开**为准（与 `mdadm --create` 打开成员盘的方式相同），不以"没有子设备、没有挂载点"为准；(2) 预检放在任何清盘动作之前——这次 nvme0n1 的签名已经被清掉，才发现 nvme1n1 用不了；(3) 预检不过时列出查得到的占用来源（内核持有者、各命名空间的挂载点、交换分区、NFS 导出），都查不到时明确提示惰性卸载；(4) `create` 失败的 stderr 写进错误信息，不能只留在日志里。节点侧的解除办法：停掉 nfs-server（它没有别的导出时），仍然不行就重启节点。`umount` 报 busy 时不要用 `-l` 掩盖，先处理占用者。

> **常见坑 (2026-12-29)：xfs 阵列格式化报 `mkfs.xfs: invalid option -- 'F'`**: RAID 创建成功之后，`mkfs.xfs -F /dev/md0` 退出码 1。根因：单盘和 RAID 两条路径都把强制覆盖的开关写死成 `-F`，那是 mkfs.ext4 的写法，mkfs.xfs 是小写 `-f`；此前真实集群只用过 ext4，xfs 配置又都是 `format_disk: false`，这条路径从未在节点上执行过。修复原则：随程序而异的参数写进一张表（`StorageConfig.MKFS_FORCE_FLAGS`），命令统一由 `_mkfs_command` 生成；`filesystem` 只接受表里的值，写了别的在加载配置时报错，不留到节点上才失败；回归测试对 xfs / ext4、单盘 / RAID 四种组合逐一核对发出的命令。

## step_08 rc-local (step_8_rc_local.py)

```
执行逻辑:
  1. 创建 systemd 服务文件（仅在不存在时创建，避免覆盖）
  2. 创建 /etc/rc.local 脚本（仅在不存在时创建，已有则确保有#!/bin/bash头和755权限）
  3. systemctl daemon-reload + enable + restart（restart 使配置立即生效）
```

> **防覆盖**: rc.local 只在不存在时创建，避免清空已有自定义内容。添加 `systemctl restart` 使服务立即生效。

## step_16 内核固定 (step_16_lock_kernel.py)

```
is_configured 判断:
  mode=keep + lock_version=false → True (跳过)
  mode=keep + lock_version=true  → 检查GRUB配置（锁定版本必须等于 uname -r，不一致返回 False）
  mode=specify                   → 检查GRUB配置

execute 逻辑:
  mode=keep + lock_version=false → SKIP
  mode=keep + lock_version=true  → 执行GRUB锁定 + update-grub(受update_grub配置控制)
  mode=specify                   → 执行GRUB锁定
```

> **常见坑1**: `is_configured()` 在 `mode=keep` 时不能直接返回 True，必须检查 `keep.lock_version`。否则 `lock_version=true` 的场景下步骤会被跳过，GRUB配置不会被修改。
>
> **常见坑2**: `KernelConfig.keep` 是 dict（config_loader.py 定义），读它必须用 `.get()`。曾经的实现用 `getattr(keep, 'lock_version', False)` 属性访问——dict 上永远返回 False，`lock_version: true` 的配置被静默忽略，锁定从未执行过（2026-10-19 修复，统一走 `_keep_flag()` helper）。同理 `update_grub` 也从同一 helper 读。
>
> **常见坑3**: 锁定后内核被升级（运行 187、锁的还是 119）不算"已配置"——重启会回退旧内核，GPU/MLNX 模块为运行内核编译，有加载失败风险。`is_configured` 校验"GRUB 锁定版本 == uname -r"，不一致返回 False 触发重新锁定。

## step_35 Kdump 崩溃转储 (step_35_kdump.py)

步骤 19 让内核在进程挂死时 panic；这一步让 panic 之后能生成 vmcore。做法与 aicloud-platform 的 deploy step_10 一致：安装 kdump-tools / kexec-tools / makedumpfile，crashkernel 按物理内存分档（不到 2 GB 用 128M，依次到 64 GB 以上用 2G，可用 `kdump.crashkernel` 指定），转储到 `/var/crash`。

```
每台节点:
  1. 读状态（一条只读命令）: 软件包、物理内存、/proc/cmdline、预留的字节数、抓取内核是否加载、服务状态、GRUB 里的 crashkernel
  2. 缺的软件包: 先 apt-get -s 模拟（有卸载项就拒绝）→ 安装 → 再逐个核对
  3. /etc/default/kdump-tools: 只设 USE_KDUMP=1 和 KDUMP_COREDIR，已有的改、没有的追加，首次改动前留 .bak
  4. /etc/default/grub.d/kdump-tools.cfg: 把这一行里的 crashkernel 换成分档值 → update-grub → 核对 grub.cfg
  5. 转储目录（新建的是 1777，已有的不改权限）+ 开机启动
  6. 当前内核已经预留了内存（重启过）才启动服务、复查；否则报告"等待重启"

生效 = 三个软件包都在 + USE_KDUMP=1 + 转储目录一致 + GRUB 带有 crashkernel
       + 实际预留的字节数 ≥ crashkernel 指定的大小 + kexec_crash_loaded=1 + kdump-tools 服务 active
```

配置：`versions.yaml` 的 `kdump` 段（`enabled` / `crashkernel` / `crash_dir`），写法与分档表见 `config/README.md`。

> **与参考项目不同的三处**（依据 kdump-tools 软件包本身，1:1.10.5ubuntu2，Ubuntu 22.04；24.04 相同）:
> - **只改两项配置，不做整份覆盖**。`/etc/default/kdump-tools` 是安装脚本从软件包的默认文件生成的，带注释和其它选项，这里只动 `USE_KDUMP` 和 `KDUMP_COREDIR`。参考项目用四行内容覆盖了整个文件，其中 `KDUMP_CMDLINE_APPEND="reset_devices irqpoll nr_cpus=1 nousb"` 去掉了软件包默认值里的 `systemd.unit=kdump-tools-dump.service`——新版软件包靠它完成转储，这里不改这一项，转储过滤参数（`MAKEDUMP_ARGS`）同理。
> - **crashkernel 的值写进软件包自带的那个文件**。Ubuntu 22.04 / 24.04 的 `/etc/default/grub.d/kdump-tools.cfg` 自带按内存分档的区间写法（128 GB 以上预留 4 GB）；这里只把这一行里的值换成分档表的值，与参考项目的 2G 保持一致，要改回 4 GB 在配置里写 `crashkernel: "4G"`。
> - **"等待重启"是单独的状态**。工具不重启节点，配置写完、还没重启时步骤算成功并给出警告；step 99 记为告警而不是失败。

> **常见坑 1（服务启动成功，却没有转储）**: `makedumpfile` 在软件包里只是推荐安装项（Recommends），不是依赖。只装 kdump-tools 时抓取内核能启动，但写不出 vmcore——aicloud-platform 2026-09-16 在 A100 集群上实测崩溃后转储为 0 字节。修复原则：安装之后按 `dpkg-query` 的状态逐个核对三个包，缺任何一个都让步骤失败，并给出离线安装的办法（原则20 的"失败必有原因"）。

> **常见坑 2（大内存机器装完默认是关闭的）**: Ubuntu 的安装程序只在"内存不超过 2048 GB，且 `/var` 剩余空间大于 5 倍内存"时把 `USE_KDUMP` 设成 1，GPU 服务器基本都不满足，装完之后 kdump 是关闭状态。修复原则：启用与否由这一步显式写 `USE_KDUMP=1`；判定时读运行态，不假定安装程序的默认值。

> **常见坑 3（内核参数里有 crashkernel，不等于已经生效）**: aicloud-platform 2026-10-13 在 DGX 出厂镜像上，只在 `/proc/cmdline` 里看到 `crashkernel=` 就判定"已生效"并跳过了全部配置——那台机器出厂的是 `crashkernel=1G-:0M`，预留为 0。另外 GRUB 里写好之后要重启才生效，重启之前预留同样是 0。修复原则：生效看三件运行态的事——实际预留的字节数不小于设定值、抓取内核已加载（`kexec_crash_loaded=1`）、服务在运行；启动参数的字样不算数（原则29）。

> **发到节点上的脚本必须在本机真实执行过**: 这一步的脚本里有引号、`$()`、sed 表达式，开发时有三处单引号没有配对，假节点按命令里的字样应答，完全看不出来。现在 `tests/test_kdump_step.py` 对每一条生成的命令做 sh / bash / dash 的语法检查（含按 `SSHConnection.execute` 的方式包进 sudo 之后的形式），并把写配置、改 GRUB、建目录三段脚本放到临时目录里执行、核对结果（原则21 的延伸）。

## step_26 RDMA设备rail统一命名 (step_26_rdma_rename.py)

目标：所有节点上 rail 口（netdev IP = `10.100.<rail>.<节点号>`，rail=0..7）的 RDMA 设备统一命名为 `mlx5_0..7`，跨节点同号即同 rail，`NCCL_IB_HCA=mlx5_0,1,2,3` 这类按名选卡才有意义。

```
命名规则:
  rail N (IP 10.100.N.x)   → mlx5_N
  非 rail 的多余 RDMA 设备  → mlx5_extra_<n> (按 netdev 名排序编号, 不占用 mlx5_0..7)
  bond 设备 (mlx5_bond_*)  → 不动 (driver 自动命名)

rail 判定 (以 IP 为准, 网卡名表只做交叉校验):
  IP 10.100.<rail>.<node> 直接给出 rail —— 对所有机型成立
  名表: enp 机型 enp156/188/204/220/94/77/26/60 = rail0-7; ens 机型 ens8/7/6/5/4/3/2/1 = rail0-7
  (反例: .9 的 enp33/36/71/... 不在表内但 IP 规律成立 —— 名表当主依据会漏机型)

节点侧 /usr/local/bin/rdma-rail-rename.sh (自愈式):
  每次运行按当前 IP 重新推导 rail → 两阶段改名(先全部腾位 railtmp_/extratmp_, 再落最终名)
  → 校验 mlx5_N 的 netdev IP 必须 10.100.N.x, 不满足 exit 非零
  开机时等 rail IP 就绪(凑满8个或连续3次计数不变, 最多60s)再执行; 幂等可重复

持久化: systemd oneshot rdma-rail-rename.service (After=network-online, enabled)
  不用 udev 逐设备 rename 的原因: 开机默认枚举会循环占名(rail5 默认叫 mlx5_0,
  rail0 默认叫 mlx5_5...), udev 并行处理事件时循环换名会随机失败且结果不确定

无 rail 口的节点 (如 k8s 节点 10.100.11.11): 发现后直接跳过, 不写任何东西
is_configured: 命名对齐 + 持久化(脚本+unit)齐全 才算已配置
```

> **常见坑 1**: 改 RDMA 设备名用的是 `rdma dev set <dev> name <new>`（RDMA 子系统），和 netdev 改名（udev `SUBSYSTEM=="net"` + `NAME=`）是两个不相干的命名空间。已删除的 `nic_renamer.py` 曾用 `ip link set` 改 RDMA 设备名，机制错误（2026-12-01 删除）；`step_26b_ethernet_rename.py` 未注册进 `ALL_STEPS`（死代码），且会把所有网卡（含 bond）改成 ethN，勿启用。
> **常见坑 2**: `is_configured` 只查命名结果不查持久化，会让"手工改过名但没装 unit"的节点被跳过——重启后命名即丢失。见事故档案 2026-09-12。

## step_34 NFS配置 (step_34_nfs_config.py)

```
share 流程:
  服务器端: 安装nfs-kernel-server → 创建导出目录 → 备份exports → 只追加缺失条目(不删除已有)
  客户端:   安装nfs-common → 创建挂载点 → 检查是否已挂载 → mount(失败则重试) → 写入fstab → 验证mountpoint

unshare 流程:
  客户端:   cd /root → umount(失败则umount -l) → sleep 2 → 验证卸载 → 清理fstab
  服务器端: 备份exports → sed删除相关行 → 验证清理 → exportfs -arv
```

> **防覆盖**: share模式不再"先删所有再逐个添加"，而是只追加缺失条目，避免丢失其他NFS配置。修改前备份 /etc/exports。

> **挂载验证**: 使用 `mountpoint -q` 验证挂载状态，而非简单的 `df -h`。挂载失败时带选项重试。

> **常见坑 (静默假成功)**: `nfs_server_node` 按 `nfs_server` **角色**查找，不看 `nfs.server` 字段。仅写 `nfs.server: xxx` 而节点无该角色时，`nfs_server_node` 为 None，`is_configured` 曾对"未配置NFS服务器"返回 True → 全部主机"已配置"跳过 → 部署假成功。现已两处修复: ① ConfigLoader 按 `nfs.server` 给匹配节点自动补 `nfs_server` 角色；② `is_configured` 在 `nfs_server_node` 为 None 时返回 False 并给出原因。核心原则: `is_configured` 中"配置缺失/异常"绝不能返回 True，只有"NFS未启用"这类确定无需动作的情况才返回 True。

> **常见坑（nfs.server 与角色脱节）**: `nfs_server_node` 按 `nfs_server` **角色**查找，不看 `nfs.server` 字段。只写 `nfs.server` 不给节点加角色时，`nfs_server_node` 为 None，`is_configured` 曾返回 `(True, "未配置NFS服务器")`——把配置缺失伪装成"已配置"，step_34 全部跳过却报"部署成功"。修复：config_loader 解析时若 `nfs.server` 匹配某节点则自动补 `nfs_server` 角色；`is_configured` 在找不到服务器节点时返回 False。教训：`is_configured` 对"配置缺失"类分支绝不能返回 True。

> **nfs.server 与角色映射 (关键坑)**: `nfs_server_node`/`client_nodes` 按 `nfs_server` **角色**查找，而 `nfs.server` 字段只存进 NFSConfig 不参与查找。仅写 `nfs.server: xxx` 不给节点加角色时，`nfs_server_node` 为 None，`is_configured` 曾把"未配置服务器"当作"已配置"返回 True → 3 台全部跳过 → **部署报成功但 NFS 实际什么都没做**。修复：ConfigLoader 解析时按 `nfs.server` 主机名自动补 `nfs_server` 角色；`is_configured` 遇 `nfs_server_node` 为 None 时返回 False。教训：`is_configured` 中任何"配置缺失/无法检查"的分支都不能返回 True，否则会伪装成部署成功。

> **常见坑（is_configured 静默跳过）**: `nfs_server_node` 按 `nfs_server` **角色**查找节点，与 `nfs.server` 字段无关。仅写 `nfs.server: xxx` 不给节点加角色时，`nfs_server_node` 为 None，`is_configured` 会返回 `(True, "未配置NFS服务器")`——把配置缺失当成"已配置"，所有主机被跳过且部署报成功。修复：① ConfigLoader 组装时按 `nfs.server` 主机名自动补 `nfs_server` 角色；② `is_configured` 遇 `nfs_server_node` 为 None 时返回 False，让配置缺失显式暴露而非静默跳过。

> **客户端检查只看挂载点**: share模式的客户端 `is_configured` 只检查 `mountpoint -q {client_mount}`，不校验挂载来源是否为目标NFS服务器。若挂载点已被其他NFS/本地盘占用（如手动挂了别的服务器），会被误判为已配置。测试环境避开方式：换一个不冲突的挂载路径。

> **nfs.server 必须映射到节点**: `nfs_server_node` 按 `nfs_server` **角色**查找节点，`nfs.server` 字段本身不参与查找。ConfigLoader 已做兜底：`nfs.server` 指向的节点若没有该角色会自动补上。但要生效，该节点必须出现在节点列表（node_batch/nodes）中——节点不在列表时 `nfs_server_node` 为 None，`is_configured` 会返回 False（修复前曾返回 True，导致 step 34 静默跳过还报"部署成功"）。原则：**配置缺失不能当作"已配置"**。

> **常见坑 (nfs.server 与角色脱节)**: `nfs_server_node` 按 `nfs_server` **角色**查找节点，早期版本不会根据 `nfs.server` 字段自动补角色。只写 `nfs.server` 而节点无该角色时，`nfs_server_node` 为 None，`is_configured` 对所有主机返回 `(True, "未配置NFS服务器")`——配置缺失被伪装成"已配置"，步骤整体跳过且最终报"部署成功"。已修复: ConfigLoader 会按 `nfs.server` 给匹配节点自动补 `nfs_server` 角色；`is_configured` 在找不到服务器节点时返回 False，让问题显式暴露。另注意: 客户端检查只看 `mountpoint -q {client_mount}`，不校验挂载来源是否为目标NFS服务器——若挂载点被其他NFS/本地盘占用（如同目录曾手动挂过别的服务器），会被误判为已配置。

> **nfs.server 必须映射到节点**: `nfs_server_node` 按 `nfs_server` **角色**查找，不看 `nfs.server` 字段。ConfigLoader 已在加载时按 `nfs.server` 自动给匹配节点补角色，但要求该节点在 `nodes`/`hosts_content` 列表里——列表没有它时 `nfs_server_node` 为 None。曾因 `is_configured` 在 None 时返回 True（把"未配置服务器"当"已配置"），3台机器全部静默跳过却报"部署成功"，现已改为返回 False 让配置错误显式暴露。

> **客户端检查只看挂载点**: `is_configured` 客户端分支只检查 `mountpoint -q {client_mount}`，不校验挂载来源是否为配置的NFS服务器。若挂载点被其他NFS（如手动测试环境）占用，会被误判为已配置。

> **nfs.server 必须映射到节点**: `nfs_server_node`/`client_nodes` 按 `nfs_server` **角色**查找节点，而 `nfs.server` 字段只存主机名。ConfigLoader 已在组装时自动给 `nfs.server` 指向的节点补 `nfs_server` 角色——前提是该节点必须在 nodes/node_batch 列表里，否则 `nfs_server_node` 为 None。历史上 `is_configured` 在 `nfs_server_node` 为 None 时返回 `True`（"未配置NFS服务器"），导致 3 台主机全部被误判"已配置"而静默跳过，最终报"部署成功"。现已改为返回 `False`，缺失服务器节点会显式暴露而不是伪装成已配置。

> **常见坑 (2026-08 修复)**: `nfs_server_node` 按 **角色** `nfs_server` 查找服务器节点，配置里的 `nfs.server` 字段原本不参与匹配。仅写 `nfs.server: xxx` 而不给节点加角色时，`nfs_server_node` 返回 None，`is_configured` 会把"未配置NFS服务器"当作"已配置"返回 True，step_34 整体静默跳过且最终报"部署成功"。修复：① config_loader 解析完节点后按 `nfs.server` 自动给匹配节点补 `nfs_server` 角色；② `is_configured` 找不到服务器节点时返回 False，让配置缺失显式暴露。另注意：客户端检查只验证 `mountpoint -q`，若客户端挂载点已被其他NFS(如手动测试环境)占用，会误判为已配置——测试时用不同挂载点(如 /share1)规避。

> **常见坑**: `nfs_server_node` 按 `nfs_server` **角色**查找，而配置里的 `nfs.server` 字段只是个字符串。若节点没有 `nfs_server` 角色（如 node_batch 场景忘了写 nodes_override），`nfs_server_node` 返回 None，`is_configured` 会把"未配置NFS服务器"当作"已配置"返回 True，step_34 静默跳过且部署报成功。修复：config_loader 组装 ClusterConfig 前按 `nfs.server` 自动补角色；`is_configured` 在无服务器节点时返回 False 暴露配置错误。另外客户端检查只看 `mountpoint -q {client_mount}`，不校验挂载来源——若挂载点是本地盘或其他服务器的NFS，也会被误判为已配置。

> **常见坑（nfs.server 必须能映射到节点）**: `nfs_server_node` 按 `nfs_server` **角色**查找节点，而配置里只写 `nfs.server: xxx` 不会自动建立映射。ConfigLoader 已修复：构建节点后按 `nfs.server` 主机名自动补 `nfs_server` 角色。但前提是该节点必须在 `node_batch` 节点列表中——服务器节点不在列表时 `nfs_server_node` 仍为 None。同时 `is_configured()` 在服务器节点缺失时返回 `False`（原来返回 True，会把配置缺失伪装成"已配置"，导致 step 34 静默跳过、部署却报成功）。

> **客户端 is_configured 只查挂载点**: 客户端侧 `is_configured` 仅检查 `mountpoint -q {client_mount}`，不校验挂载来源是否为配置的 NFS 服务器。若挂载点被其他 NFS（如手动搭建的测试环境）占用，会被误判为已配置并跳过。测试时用不同的挂载路径（如 /share1）避开。

> **nfs.server与角色映射**: `nfs_server_node`/`client_nodes` 按 `nfs_server` **角色**查找，不看 `nfs.server` 字段。ConfigLoader 已修复为：`nfs.server` 指向的节点若无该角色则自动补上。此前只写 `nfs.server` 不加角色时，`is_configured` 会把"未配置NFS服务器"当作"已配置"返回 True，3 台全部跳过且报部署成功——配置缺失绝不能映射为"已配置"。

## step_10 创建用户 (step_10_create_user.py)

```
创建ubuntu用户: uid=1000 gid=1000 (Ubuntu默认第一个用户)
  groupadd -g 1000 → useradd -u 1000 -g 1000 -m -s /bin/bash → sudoers.d → .ssh目录
  默认不创建，需配置 create_users: true
```

> **uid/gid 1000**: Ubuntu系统默认第一个用户的uid/gid是1000，保持一致避免权限混乱。

## step_22/23/24 GPU驱动 + CUDA安装

### step_23 fabricmanager (step_23_fabricmanager.py)

```
安装优先级:
  方法0: fabricmanager_local_file 配置且文件存在 → put_file上传 → dpkg -i
  方法1: NVIDIA官方仓库 smart_download (多个Ubuntu版本URL回退) → dpkg -i
  方法2: apt安装 (cuda-keyring + apt-get install fabricmanager-*)

NVLink检测: nvidia-smi nvlink --status | grep GPU, 无NVLink的节点跳过
版本对齐: fabricmanager分支必须与nvidia驱动主版本一致 (590驱动配590 fabricmanager)
```

> **本地deb优先**: `fabricmanager_local_file` 配置在 `versions.yaml` 的 `nvidia_driver` 下,留空走在线下载。路径解析规则同 `local_file` (相对路径基于项目根目录)。在线下载失败时,本地deb是唯一可靠兜底。

> **版本错配风险**: fabricmanager与驱动不同分支时服务能起来、8卡也能被访问,但NVLink拓扑可能降级或日志告警,长期不稳定。装前确认 deb 版本与 `nvidia_driver.version` 主版本号一致。

> **dpkg -i不解析依赖**: `dpkg -i` 只装包本身,缺依赖时报错并留包于未配置状态,需 `apt-get install -f -y` 补。step_23 已将两步合并为 `dpkg -i ... || apt-get install -f -y`。

### step_24 CUDA Toolkit (step_24_cuda_toolkit.py)

```
安装流程:
  1. _detect_cuda_batch: nvcc -V / version.txt / /usr/local/cuda-* 三法检测
  2. 主版本.次版本匹配（13.0 对 13.0.0）→ 跳过; 不匹配（13.1 对 13.0）→ 卸载重装; 无CUDA → 直接安装
  3. _uninstall_cuda_batch: cuda-uninstaller + 残留文件清理 + 环境变量清理
  4. _prepare_package: 本地/local_file/download_url 三选一准备安装包
  5. _install_cuda_batch: .run --toolkit --no-drm --silent → 软链/usr/local/cuda → /etc/profile环境变量 → nvcc -V验证

is_configured: mode=keep直接True; 否则按nvcc版本与目标版本的主版本.次版本比对
```

> **常见坑（只比主版本号）**: 原实现只要主版本号相同就视为已安装：目标 13.0.0、节点上装的是 13.1 时被跳过。修复原则：CUDA Toolkit 以主版本.次版本区分（13.0 / 12.8 / 13.1），第三段是修补版本号，不参与比较（`toolkit_version`）；安装后的验证同样核对主版本.次版本，不能只在输出里找到主版本号就算通过（2026-12-22）。

> **卸载不再用 apt purge (关键)**: 原 `_uninstall_cuda_batch` 含 `apt-get purge 'cuda*' 'libcuda*' 'nvidia-cuda*'`,已删除。原因: `'libcuda*'` 会误伤驱动的 `libcuda1` 用户态库 (nvidia-smi/fabricmanager/container toolkit 全依赖它),purge后驱动用户态断裂。toolkit通过 `cuda-uninstaller` + 残留文件清理即可干净卸载。`nvidia-fabricmanager` 包名不含cuda,本就不受这三个通配符影响。

> **安装前不再 apt 装依赖**: 原 `_install_deps_batch` (apt-get install build-essential libglu1-mesa ...) 已删除。CUDA `.run` 安装包 `--toolkit --silent` 自带所需依赖,无需预先apt安装。

> **.run安装的驱动不受dpkg管理**: `.run` 包安装的 `libcuda.so.1` 直接放在 `/usr/lib/x86_64-linux-gnu/` 下,不走dpkg,故 `dpkg -l | grep libcuda` 空输出是正常现象 (非被purge),用 `ls libcuda.so*` + `ldconfig -p` 验证才准确。

### step_44 GPU Burn压测 (step_44_gpuburn.py)

```
执行流程:
  1. _get_compile_hosts 按编译策略选编译节点 (single_node/role_based/local)
     —— 编译节点选择逻辑已统一到 BaseStep._get_compile_hosts，
        步骤 40/41/44/45 共用一份实现（2026-09-11 重构，四份拷贝合一）；
        step_44 额外支持 gpuburn_compile_strategy 覆盖全局值
  2. 编译节点: 获取compute_cap(nvidia-smi) + cuda_version(nvcc) → 强制重编
  3. _upload_and_build_gpuburn: 上传zip → 解压 → 恢复Makefile_bk → sed改COMPUTE/CUDA_VERSION → make
  4. 所有GPU节点并行 _run_test_on_host: 逐档运行，每档 {duration} 秒
     默认只跑 tc(-tc)；档位由 test_packages.gpuburn_modes 或命令行 --gpuburn-modes 决定
     （dp=-d 双精度，sp=单精度，tc=Tensor Core；两者都没指定时是 tc）
     每档跑完 pkill -9 -x gpu_burn 清掉残留进程（它们继续占显存；用 -x 按进程名匹配，不能用 -f）
     每档的结论由输出决定（bench_parsers.parse_gpuburn_log / gpuburn_verdict），见"性能测试步骤"

nvcc自动检测: 优先 /usr/local/cuda/bin/nvcc, 回退 PATH 中的 nvcc
  (CUDA装在/usr/local/cuda但不在PATH时, nvcc命令不可用, 必须显式走绝对路径)
```

> **gpuburn_compile_strategy** (versions.yaml test_packages 段): GPU Burn 专属编译策略，覆盖全局 compile_strategy，仅 step_44 生效；留空跟随全局。典型用法：全局 role_based（NCCL 多节点测试按角色编译）+ gpuburn_compile_strategy: single_node（GPU Burn 只在第一台编，toolkit_dir 在 NFS 上全节点共享二进制）。注意 role_based 选的是**所有**带角色的节点而非第一台——"只编一次"的错觉来自 NFS 共享 + 各 build 函数的"已存在则跳过"检查。

> **skip_if_configured=False**: 压测步骤强制运行,不因 `gpu_burn` 二进制存在就跳过。否则toolkit版本变化后仍复用旧二进制,PTX不兼容。

> **强制重编**: 每次都 `_upload_and_build_gpuburn`,先 `make clean` 再 `make`。确保 `compare.ptx` 用当前toolkit重新生成,避免旧toolkit编出的PTX在新环境报 `unsupported toolchain`。

> **Makefile不修改CUDAPATH**: gpu-burn Makefile内置自动检测 (`/usr/bin/nvcc`→`/usr`,否则`/usr/local/cuda`)。原 `sed 's|CUDAPATH ?= /usr|...|/usr/local/cuda|'` 有缺陷: `CUDAPATH ?= /usr` 是 `CUDAPATH ?= /usr/local/cuda` 的子串,替换第二分支行会得到 `/usr/local/cuda/local/cuda` 双重路径。已删除该sed,仅改COMPUTE和CUDA_VERSION。

> **Makefile幂等**: 编译前从 `Makefile_bk` 恢复干净Makefile (备份存在则恢复,否则首次备份),避免重复执行复用被污染的Makefile。

> **PTX toolchain不兼容**: `cuModuleLoad` 报 `PTX was compiled with an unsupported toolchain` = 编译compare.ptx的nvcc工具链版本高于驱动能JIT的PTX ISA。根因是toolkit版本高于driver (如toolkit 13.1 + driver 580)。解决: 降toolkit到与driver匹配 (如13.0),强制重编重新生成PTX。

## 性能测试步骤 step_40~46 (steps + utils/bench_parsers.py)

口径沿用 aicloud-platform 的 `skills/tests` 同名测试。改这些步骤前先对照平台当前的做法：迭代次数、原语清单、判定阈值都来自那边的用户规约。

| 步骤 | 测什么 | 怎样算有结果 | 结论 |
|------|--------|--------------|------|
| 40 cuBLAS | 每卡 8 种精度的矩阵乘算力 | 每卡每种精度都有 `Gflops =` 数值 | 缺任何一项即失败；卡间偏差超过 5% 提示慢卡 |
| 41 NCCL 单机 | 默认测 all_reduce 和 alltoall 两个原语（可配置扩到四个并加跑 Ring） | 退出码为 0，且结果表每一行都读到了带宽 | 任一项没有结果即失败；只记录，不设阈值 |
| 42 NCCL 配对 | 相邻两卡一组跑 all_reduce | 同上 | 任一组没有结果即失败；平均带宽不到最快一组 60% 提示 |
| 43 sysbench | 线程数从 1 倍增到满核，每档固定秒数 | 至少有一档读到 `events per second` | 一档都没有即失败；只记录 |
| 44 GPU Burn | 默认只跑 Tensor Core 一档；档位可选 dp / sp / tc | 输出里有 `Tested N GPUs` 汇总 | 掉卡、计算错误、温度达到 90°C 即失败；算力偏差超过 10% 或温度超过 88°C 告警 |
| 46 STREAM | CPU 内存带宽（Copy / Scale / Add / Triad） | 输出里有 `Triad:` 行 | 验收值优先；否则按理论带宽利用率（不低于 85% 通过、60% 到 85% 告警、低于 60% 失败）；理论值未知时只记录 |

> **有效结果看输出，不看退出码**: NCCL-Tests 遇到网络或环境问题会带着报错退出，gpu_burn 被杀死时没有 `Tested N GPUs` 汇总，STREAM 被系统杀掉时没有结果表。每个测试都有一套"怎样算有结果"的判定（`bench_parsers.py`），步骤按它和各项结果的汇总结算成败（原则23，2026-12-22）。

> **常见坑 1（配对测试永远"成功"）**: step 42 的 `_run_test_on_host` 不论每组结果如何都返回 `success: True`，失败的配对只在日志里。修复原则：步骤的成败必须由每一项结果汇总结算，不能在函数末尾写死 True。

> **常见坑 2（按列号解析结果表）**: NCCL-Tests 的表头随版本和原语变化：2.18 的 all_reduce 比 2.12 多出 `redop` / `root` 两列，in-place 与 out-of-place 的先后顺序不固定，`#wrong` 列可能是 `N/A`。按固定列号或 `awk '{print $10}'` 取值，换一个原语就会读错。修复原则：列的含义从表头行读出来再取数（`parse_nccl_tests_log`），样本用节点上的真实日志写测试（原则21，2026-12-22）。

> **常见坑 3（装一个小工具却卸掉了别的软件）**: step 43 原来直接 `apt install -y sysbench`。在软件包有依赖冲突的机器上（网络驱动常自带一套依赖），apt 的方案里可能包含卸载项。修复原则：自动安装软件包之前先 `apt-get -s` 模拟，方案里有要卸载的包就拒绝并提示人工检查。

> **常见坑 4（工具装过之后测试不再运行）**: 2026-12-22，`--step 43` 在已装 sysbench 的节点上输出 `1 台主机已配置，跳过`，步骤状态 SKIPPED，随后报"部署成功"，实际一个线程档位都没测。根因是两个设定叠在一起：step 40 / 42 / 43 的 `is_configured()` 回答的是"测试工具是否存在"，而 `BaseStep.run()` 默认把 `is_configured()` 为 True 的节点整步跳过。对配置步骤这是幂等，对测试步骤等于"只在第一次安装时测一次"。同一个需求当时有三种写法：40 / 42 / 43 会被跳过，41 / 45 靠 `is_configured()` 恒返回 False 躲过，44 / 46 设了 `skip_if_configured = False`。修复原则：测试步骤每次运行都要产生新的结果，一律设 `skip_if_configured = False`，"工具已安装"不能表示完成；这类问题在日志里长得和正常的幂等跳过一模一样，靠事后读日志发现不了，所以由测试 `TestTestStepsAlwaysRun` 对 40 到 46 逐个断言"工具已存在也必须执行"（原则20，2026-12-22）。

> **STREAM 的理论带宽**: 通道数从 dmidecode 的内存条 Locator 名称里辨认（如 `ChannelA-DIMM0`）。不少机型（如编号是 `A1..A16 / B1..B16` 的）不含通道名，这时算不出理论带宽，结论是"只记录实测值"——不得编造理论值；这类机型按实际通道数配置 `test_packages.stream_channels`。理论带宽按**实际运行频率**（Configured Memory Speed）计算，同一通道插两条内存时频率会被调低，按标称频率算会虚高。数组规模写进源码（1 亿个元素）后再编译，保证每个数组都远大于 CPU 三级缓存，否则结果虚高。

> **测试目录建不出来**: 测试步骤以部署用户身份在 `toolkit_dir` / `result_dir` / `log_dir` 里放源码、编译、写结果。目录建不出来时后面每一步都会失败，真正的原因被"上传失败"盖住，所以统一走 `BaseStep._ensure_remote_dirs()`，建不出来就直接报清是哪个目录、以哪个用户的身份、为什么。以非 root 用户跑测试时，`work_dir` 必须是对该用户可写的目录。

> **常见坑 5（读回大日志时命令不返回）**: 2026-12-23，gpu_burn 跑完 900 秒后用 `cat` 读回 6.5 MB 的日志（约 2 万行 `\r` 分隔的进度），`cat` 一直不返回，只能 Ctrl+C。根因在 `SSHConnection.execute()`：先 `recv_exit_status()` 再 `stdout.read()`。输出超过 SSH 通道窗口（paramiko 默认 2 MB）时对端被写满，发不出后面的数据，也不发退出码，两边互相等待。此前没有暴露，是因为从未有单条命令的输出超过 2 MB。修复原则：远程命令一律先读完 stdout / stderr（两个流同时读，否则 stderr 写满窗口同样会卡住 stdout），再取退出码（`_read_command_output`）；超时含义保持为"等待期间多长时间没有数据"（原则24，2026-12-23）。

> **常见坑 6（预编译的测试程序与节点的 CUDA 版本不一致）**: `cublasMatmulBench` 是预编译程序，原来只有按 CUDA 12 编译的一份（`packages/cublasMatmulBench`），需要 `libcublasLt.so.12`。节点上只装了 CUDA 13 时，8 张卡 × 8 种精度各报一次 `error while loading shared libraries: libcublasLt.so.12`，带 `-p=0` 的重试同样无效，最后只给出"N 项没有算力结果"（2026-12-23，A100 + CUDA 13.0）。现在的做法分三层：`(1)` 程序按主版本各备一份，`cublasMatmulBench_cu12` 和 `cublasMatmulBench_cu13`（与前者是同一个工具、按 CUDA 13 重新编译的版本），步骤 40 先看节点上有哪些主版本的 cuBLAS 库，优先用一致的那份——CUDA 13 的节点直接用 cu13，不需要任何补丁；`(2)` 对应的那份缺失时用另一份，做法同 aicloud-platform 的 `ensure_cuda12_compat`：缺的库先在节点上找同名库做软链接，找不到就把本地的 CUDA 12 运行库包（`packages/cuda12_compat-libs.tar.gz`，配置项 `test_packages.cublas_cuda12_compat`）解压到 `toolkit_dir/cuda12_compat`，运行时放在 `LD_LIBRARY_PATH` 最前面（新驱动可以直接运行 CUDA 12 的程序）；`(3)` 两份都不能用时直接报告缺什么，不再对每张卡逐个重试。库路径里始终带着本机 CUDA 的 `lib64`，因为程序依赖的 `libcublasLt.so.13` 多数机器上只在那个目录里。新程序多了一个预热参数 `-W`（默认 100 次），FP64 一次迭代要半秒左右，所以步骤 40 通过 `cublas_warmup`（默认 20）控制；老程序没有这个参数，步骤会在运行前查一次程序的帮助输出。同一轮还修了相邻的问题：A100 / A800 没有 FP8 Tensor Core，却照样测 FP8，结果每张卡都缺一项、整步判失败——测试项要按硬件能力取舍（规格表 `cublas_modes`），不支持的记为"不适用"。修复原则：预编译工具运行前先自检"能不能加载、支持哪些参数"，一次说清原因，不要让同一个错误在每一张卡、每一种参数上重复出现（原则25，2026-12-23）。

> **读取大段输出不进日志**: 读内存信息、读测试日志是为了在控制机上解析，动辄上千行。用 `_read_remote_file()`，或给 `execute_on_host` 传 `log_output=False`。

## 性能测试报告 step_47 (src/report/)

步骤 47 汇总步骤 40~46 的结果，输出"实测值 / 理论值 / 实测与理论之比 / 验收线 / 结论"的对比报告，以及一份机器配置和"问题与建议"。目标机器通常不能联网，所以排版只依赖 Python 标准库，产物是 Markdown 和一份不引用任何外部资源的 HTML（浏览器打开可直接打印成 PDF）。

```
src/report/
  hardware.py   采集哪些只读命令（lscpu / nvidia-smi / dmidecode / ibstat…）以及各自的解析
  collect.py    从节点读回硬件信息和结果文件 → 采集目录（每台节点一个子目录）；打成 tar.gz；解包时拒绝越界路径
  theory.py     理论值与验收线（取自 aicloud-platform 的 skills/tests/profiles/gpu_profiles.yaml）和各测试的理论公式
  analyze.py    从一个节点的原始数据算出每一项的实测、理论、利用率、结论
  customer.py   客户口径：实测值与参照数据（工具里记录的、指定的以前的测试数据，或本次报告里的其它节点）比较后重新判定结论（只支持 A100）
  render.py     同时产出 Markdown 和 HTML；也可直接运行：python src/report/render.py <采集目录或 tar.gz> [-o 输出目录] [--audience internal|customer] [--baseline 以前的测试数据]
```

不能连接节点时，在节点上运行 `scripts/collect_hardware_information.sh` 手工采集（`set -u`；命令失败时在文件末尾记下 `##### EXIT CODE: n`，与步骤 47 的采集格式一致）。

**采集失败不等于"查过了、没有"**。某条命令没有执行成功（文件里记有退出码）时，这一项按"未采集"处理，不参与任何推断。否则 `nvidia-smi` 没装或没权限会被解析成"没有 NVLink"、"没有显卡"，进而套用错误的理论值（例如把 A100 按 PCIe 计算）。命令执行成功而结果为空时才按实测处理。

**采集与排版分离**。采集目录既是排版的输入，也是留档：目标机器上出不了报告时，把 `report/bundle_*.tar.gz` 拷到任意有 Python 的机器上重新生成。只有手工拷来的结果文件、没有采集目录时也能出报告（当作一个节点，显卡型号从日志里认，可附带一个 `hardware/` 目录）。

**一台节点只用它自己的结果文件**。结果目录（`result_dir`）是多台节点共用、长期沿用的，节点改过主机名之后，旧主机名的结果文件还留在里面（2026-12-23 的 A100 节点：改名前的 `kworker-16-gpu`、`kworker-09-gpu` 的旧文件与本次的 `kworker-02-gpu` 并存）。同一个测试在一次运行里只产生一份结果文件，分析时读到两份就只能取其中一份，所以采集（`collect.collect_node`）和分析（`analyze.split_logs`）都只认文件名以本节点主机名结尾的文件，报告里写明忽略了多少个其它主机名的文件。"文件名里带主机名"由 `analyze.hostname_of` 识别，格式是 `<前缀>_<主机名>.log`（前缀：NCCL 原语 `all_reduce_perf` 等，可再带 `_ring` / `_tree`；`gpuburn_<档位>`；`stream` / `stream_summary`；`sysbench`；`cublas`），主机名里没有下划线。cuBLAS 的每卡原始文件是 `cublas_<模式>_gpu<N>[_retry]_<主机名>.log`，同样按主机名归属。2026-12-24 之前它不带主机名：`log_dir` 也是共用的，各节点并行测试时写进同一个文件，步骤 40 跑完从里面读回的算力可能是另一台节点的，汇总文件里的数值也就跟着错了。现在两种文件名都认，旧的不带主机名的原始文件只用来判断有没有缺库报错，数值仍以步骤 40 的汇总文件 `cublas_<主机名>.log` 为准。

> **常见坑 1（旧主机名的结果文件被当成本次的）**: 2026-12-23，同一份采集数据里，GPU Burn 报告"GPU 1（28975 GFLOPS）、GPU 2~7（0 GFLOPS）、卡间偏差 80%"、NCCL alltoall 报告"低于验收线 2.1%，不达标"，而单看本次的日志，GPU Burn 是 8 张卡 140~146 TFLOPS、alltoall 是 216.37 GB/s（达标）。根因：结果目录里留着这台节点改名之前的两份旧文件（其中 GPU Burn 那份是一次 9 秒就被终止的测试），`analyze_gpuburn` 和 `analyze_nccl` 按文件名顺序遍历所有匹配的文件、后面的覆盖前面的，旧文件的文件名排在本次文件的后面；`_nccl_log` 在文件名不以本节点主机名结尾时还会放宽成"默认算法"照常识别；STREAM、sysbench 取的是"第一个匹配的文件"，同样取决于顺序。另外手工拷贝目录时，主机名原来取"文件名最后一段里出现最多的"，cuBLAS 的每卡重试文件（`…_retry.log`，每次运行有几十个）一多就把主机名认成了 `retry`。修复原则：同一个测试读到多份结果文件时按归属（文件名里的主机名）选择，不按遍历顺序；不知道归属的文件不能当作权威数据（原则26）。

> **常见坑 2（实测值超过理论峰值）**: A100 上 cuBLAS 的 FP64（ddd）实测 19.4 TFLOPS，报告写"理论值 9.7 TFLOPS、占理论峰值的 200%、达标"。规格表里的 `theoretical_fp64_tflops: 9.7` 是向量的 FP64 峰值，而 cuBLAS 的 FP64 矩阵乘（以及 GPU Burn 的 `-d` 档）走 FP64 Tensor Core，A100 的峰值是 19.5 TFLOPS（参考项目同一份规格的 `tensor_core_performance` 里写着 "FP64 Tensor 19.5"）。实测是合理的，错的是理论值。修复原则：理论值按实测项实际使用的执行单元取；利用率超过 100% 时必须能解释，解释不了就先查理论值（原则27）。

> **常见坑 3（"只记录"的指标里藏着异常，没有人看）**: 同一次报告里 STREAM 的 Triad 237.8 GB/s（理论值的 63%，告警），Copy、Scale 标为"只记录"，利用率分别写成 50%、26%，看不出是否合理。看原始日志才知道两件事：`(1)` Scale（97.8 GB/s）只有 Copy（188.7 GB/s）的一半，而两者读写的字节数完全相同、正常应当接近；`(2)` 各次运行的耗时相差好几倍（Copy 最快 8.5 ms、平均 39.7 ms），报告的是最快一次的数值，说明测试期间机器并不稳定。同时 Copy / Scale 与理论带宽的比值没有可比性（它们每个元素读 1 个写 1 个，Triad 读 2 个写 1 个；多数机器上 Copy、Scale 比 Triad 低 10%~20% 属正常）。现在：Copy / Scale / Add 改为和 Triad 比较；Scale 低于 Copy 的 85% 记为"告警"并写入"问题与建议"；任一内核的平均耗时超过最快一次的 2 倍时，在 Triad 一行写明并建议在机器空闲时复测。修复原则：不参与判定的指标也要做基本的一致性检查，测试过程不稳定要在报告里说出来，不能只留一个数（原则28）。

**三类数据不能混用，报告里分别列出**（沿用参考项目的规定）：

```
实测值   结果文件里的数值，一个节点一个结果，不做跨节点平均
理论值   厂商规格：算力为稠密非稀疏 TFLOPS；NVLink 取双向合计值的一半作为机内互联的单向带宽；
         厂商没有公布的（如 hsh / hss 的峰值、A100 的 FP8）不推算，显示"无理论值"
验收线   项目验收要求，判定的最高优先级；没有验收线时按利用率阈值判定，或只记录
```

理论公式同参考项目的 `nccl_theory.py`：单机 ring 类原语（all_reduce / all_gather / reduce_scatter）的总线带宽上限 ≈ 机内互联单向带宽；alltoall 的算法带宽上限 = 单向带宽 × P/(P-1)。

**与参考项目不同的两处**，都是针对它暴露出的问题：`(1)` 参考项目的 `gpu_profiles.yaml` 文件头写 NVLink 带宽是单向值，而它的代码按双向值减半使用；这里以代码为准，并在报告里写明口径。`(2)` 读不到内存条信息时（dmidecode 需要根权限，不少机型或虚拟化环境下读不到；参考项目因此有 64 次 STREAM 都判为"理论值未知"），按 CPU 型号的平台规格估算内存通道数和速率（`theory.memory_platform`），报告里注明是估算；认不出的 CPU 仍然不给理论值。通道数和速率**各自**按"配置 > 节点上读到的 > 平台规格"取值：通道名认不出来时，仍然用读到的实际运行频率（2026-12-23 GIGABYTE G492 的 A100 节点：内存标称 3200 MT/s、实际运行在 2933 MT/s，用估算的 3200 会把理论带宽算高 9%，STREAM 的结论从"告警"变成"不达标"）。通道名除了 `ChannelA-DIMM0` 这种写法，也认 `DIMM_P0_A0` 这类"通道字母 + 槽位号"的命名；`A1~A16` 这种按序号编号的、`DIMM1` 这种不分通道的，视为没有通道信息。运行频率低于内存条的标称值也不一定是降频：EPYC 7003 每条通道插 2 根时平台规格就是 2933 MT/s（技嘉《Memory Population Guidelines for AMD EPYC 7003》），报告按这个规则说明（`theory.memory_speed_note`）；没有查过厂商文档的平台只提示"原因待查"，不下结论。

> **判定用的数值**: NCCL 取各消息规格里最大的带宽（ring 类看总线带宽，alltoall 另看算法带宽）；GPU Burn 取每卡算力的平均值；cuBLAS 取各卡平均值，卡间偏差另行提示；STREAM 以 Triad 为准；利用率 = 实测 ÷ 理论，不截断（实测可以高于理论）。显式给出的验收线（如 all_reduce ≥ 230 GB/s）不达标记为"不达标"；参考项目里"低于验收线只提示"的 cuBLAS tc / GPU Burn tc 两处，沿用它的做法记为"告警"。

**客户口径（`test_packages.report_audience: customer` 或 `--report-audience customer`）**的报告每项只列实测值和结论，不出现理论值、验收线和"仅记录"。理论值和验收线是内部数据；没有基准的项也不能只留一个数（原则28），所以每一项都必须有结论。结论由实测值与参照数据的差距得出：差距在容差内为达标，超过告警上限为不达标（容差在 `customer.TOLERANCES`，按数值的稳定程度分三类：cuBLAS 5% / 15%，带宽与通信类 10% / 20%）。参照数据的数值、差距和说明列都不写进报告；未达标的项只在"问题与建议"里写出与参照数据无关的原因（显卡报错、温度超限、测试过程不稳定等）。

参照数据从哪里来，决定了被测节点和谁比：

- **默认：工具里记录的参照数据**（`customer.RECORDED_BASELINES`）。A100 记录的是 2026-12-23 `kworker-02-gpu`、`kworker-23-gpu` 两次测试里各项的最佳值，单张显卡取最快的一张；数值就是 `customer.baseline_of` 对这两份 `bundle_*.tar.gz` 的输出。所以客户口径不需要别的参数，**一次只测一台节点也能出报告**，现场一台节点一份报告。STREAM、sysbench 的数值取决于 CPU 和内存的型号，被测机器的机型与记录时的不同，要用 `--report-baseline` 指定同一机型的测试数据。
- **指定了以前的测试数据**（`--report-baseline` 或 `test_packages.report_baseline`，可以给多份）：每一项取其中各节点的最佳值，单张显卡取其中最快的，用它代替记录的那一份。被测的每台节点都与它比较，本次报告里的节点之间不再互相比较。
- **参照数据里没有的项**（例如后来新增的测试项）：以本次报告里的其它节点为参照（每一项取各节点的最佳值），只有一台节点有这一项的结果时不做差距判定。记录按 `analyze.py` 给出的项目名匹配，项目名改了记录就对不上，`tests/test_report.py` 里有一项检查这一点，改名时要同步更新记录。

与理论值无关的检查（GPU Burn 的每卡结论和温度、STREAM 各次运行是否稳定、Scale 与 Copy 是否接近、sysbench 的多线程扩展效率）在两种口径下都保留。几条约束：

- **只支持 A100**，被测节点和参照数据都要求是 A100。不同型号之间的数值没有可比性。条件不满足时步骤 47 直接失败并保留原始数据包，**不退回内部口径**：悄悄换回内部口径，一份带理论值和验收线的报告就可能被当成客户报告发出去。
- **版式以客户报告的模板为准**。每一项只有实测值和结论；没有运行、不适用的项不列；NCCL 只列总线带宽；STREAM 的 Copy、Scale、Add、Triad 四个内核都列出来，并在表后说明它们之间带宽差别的由来。列哪些条目由 `customer._listed` 决定，改动之前先确认客户那边需要的样式。
- **结论要在所有节点分析完之后一起算**。内部口径是逐台节点独立判定的；客户口径的参照来自其它数据，所以在全部节点分析完之后由 `customer.apply` 统一重新判定，`render.py` 只负责更换表头和口径说明。
- **新增测试项时要同时定出客户口径的判法**。`customer.apply` 发现还有判不出的行（即内部口径里的"仅记录"）会报错，不出报告。

> **常见坑 4（一张偏慢的显卡牵连别的节点）**: 客户口径的初版把所有节点的显卡放在一起找出"比最快的慢"的卡，再把结论写到当时正在处理的那台节点上。结果一台节点里的一张慢卡，让另一台节点的同一项也被判成不达标。根因：比较用的基准（最快的显卡）和结论的归属（这张卡所在的节点）混在了一起。修复原则：跨节点比较得出的基准可以共用，结论只落在产生它的那台节点上（原则26 的延伸）。

## test_packages 目录配置 (config_loader.py → step 40~46)

`versions.yaml` 的 `test_packages` 里路径分两类，不能混：

```
节点侧路径: work_dir / build_dir / toolkit_dir / result_dir / log_dir
            原样拼进节点命令执行；可写 ${work_dir} 这类占位符（引用 test_packages 里的字符串字段）
控制机路径: packages_dir 及各包路径 (nccl / nccl_tests / gpu_burn / openmpi / cublas_bench)
            本地上传用的文件；包路径相对于 packages_dir
两类都支持相对路径，基于项目根目录解析
```

> **常见坑（节点上出现控制机路径）**: 日志里节点命令带着 `/Users/xxx/gpu-cluster-deploy/${work_dir}/test_run/toolkit`，并在客户节点上建出了这个目录。根因：`toolkit_dir: "${work_dir}/test_run/toolkit"` 不以 `/` 开头，被当成相对路径拼上控制机的项目根目录后原样发到节点；节点 shell 把 `${work_dir}` 展开成空串，实际建出 `.../gpu-cluster-deploy/test_run/...`；隧道 SFTP 不走 shell，拿到带字面量 `${work_dir}` 的路径找不到父目录而失败，回退到跳板机 scp 中转（走 shell，又被展开成空）所以显示"上传成功"。修复原则：占位符必须在 `isabs` 判断**之前**展开；引用了未配置的字段、或展开后残留 `$`，一律在加载配置时报错，不允许带着没解析的路径去连机器（原则19，2026-11-29）。

## BaseStep 生命周期 (base.py)

```
run() → pre_check → check_all_configured → execute → post_check
         (可跳过)    (skip_if_configured)   (可重试)   (验证)
```

> **skip_if_configured 机制**: `is_configured()` 返回 True 的节点会被跳过，不再执行。新步骤必须实现 `is_configured()` 才能受益。
>
> 只适用于"把节点配置到目标状态"的步骤。只读检查和每次都要跑的测试步骤必须设 `skip_if_configured = False`，否则会像 step 00、step 40 / 42 / 43 那样被整步跳过还报"成功"（"性能测试步骤"常见坑 4）。
>
> **只差重启的节点**: 配置已经全部写入、要重启才生效的步骤（如 step 35），`is_configured()` 照常返回 False，同时让 `waiting_for_reboot()` 返回 True。step 99 据此把这类节点记成"等待重启"的告警，而不是"未配置"的失败（原则29）。

## 模块化执行框架 (deployment/)

只在 `--new-cli` 模式下使用，`main.py --step / --phase` 的常规流程不经过它。它自建 BatchExecutor，批次不计入 main.py 收尾汇总。分类的权威来源是 `src/steps/__init__.py` 的 `STEP_METADATA`；`step_adapter.STEP_CATEGORY_MAP` 是给 `--new-cli` 用的另一张表。

> **常见坑（步骤分类永远落到 CUSTOM，或被归成 SYSTEM）**: `get_step_category` 有三个叠加的问题：① 用 `startswith` 查表，`"step_2"` 排在 `"step_20"` 之前，step_10 / 18 / 20~28 / 34 全被归成 SYSTEM；② 调用方传的是 `BaseStep.step_id`（`"26"`），表里的键带 `step_` 前缀，真实步骤一个都匹配不上；③ 真实 ID 带前导零（`"06"`、`"00"`），表里的键不带（`"step_6"`、`"step_0"`）。修复原则：查表前先把 ID 归一化（补前缀、去前导零），再按完整键匹配；前缀匹配必须要求后面紧跟非数字（2026-12-01）。

## 关键数据模型 (models/cluster.py)

| 模型 | 用途 |
|------|------|
| ClusterConfig | 顶层配置，聚合所有子配置 |
| JumphostConfig | 跳板机: host/port/auth/node_auth |
| NodeConfig | 节点: hostname/ip/username/password/roles/storage |
| SSHKeyConfig | 免密: enabled/users/private_key/public_key |
| TimeSyncConfig | 时间同步+DNS: server/timezone/dns_servers |
| DeploymentConfig | 部署: parallel/max_workers/timeout/retry |
| NetworkConfig | 网络: compute/storage/management 三段(compute/storage 的带宽测试参数、interfaces、rdma_devices) + ib_write_bw + step 00 的 device_consistency_check + 旧格式 compute_nics/storage_nics/management_nics。`interfaces`/`rdma_devices`/`enabled` 和旧格式列表经 `has_network_config()`、`get_network_interfaces()` 被 step 34、step 45、IPResolver 消费；`skip_performance_test`、`skip_inter_host_test` 没有消费方。旧的 `nics`、`nic_rename` 两段及其模型已随 nic_mapper / nic_renamer 删除 |

> **SSHKeyConfig.private_key / public_key 字段已定义但未使用**——当前源密钥由运行时从跳板机/本机获取，不来自配置文件。

## 事故档案

### 2026-08-21 NFS "部署成功"但实际未配置（step_34）

现象：run.sh 输出 `[34] 3 台主机已配置，跳过` + `部署成功`，但登录节点检查发现 nfs-server 未安装、/etc/exports 为空、挂载点不存在。

因果链：
1. 配置只写了 `nfs.server: instance-jmr2u7tl`，没有任何节点带 `nfs_server` 角色
2. `ClusterConfig.nfs_server_node` 只按角色查找 → None
3. `step_34.is_configured` 对"服务器节点为 None"返回 `(True, "未配置NFS服务器")`——把配置缺失当作"无需配置"
4. BaseStep 的 skip_if_configured 机制把 True 固化解释为"目标已达成" → 步骤整体跳过 → 编排器判定成功

超越本 bug 的教训：
- **skip 机制会放大误报**：`is_configured` 返回 True 后没有任何二次验证，中间层任何"善意的默认值"都会变成静默假成功
- **不被消费的显式配置字段最危险**：`nfs.server` 看起来正确，排查者会本能跳过它去别处找问题。新配置字段要么被消费、要么加载时报错，不能沉默忽略
- **验证部署要用独立通道**：部署工具的"成功"只代表它的检查逻辑通过了；确认真实生效必须直接登录节点查 systemctl / mount / 文件内容

修复：① config_loader 按 `nfs.server` 给匹配节点补 `nfs_server` 角色；② `is_configured` 在服务器节点缺失时返回 False 并说明原因。

### 2026-09-07 GPU Burn 上传 Permission denied（step_44，h800-test9.7 集群）

现象：`put_file` 上传 gpu-burn 源码到 100.126.2.41 失败，stderr 为 `root@100.126.2.41: Permission denied (publickey,password)`；但同一节点上的命令执行（nvidia-smi、make 等）全部正常。31（跳板机自身）上传正常，只有走中转的目标节点失败。

因果链：
1. 该集群节点用密码认证（nodes[].password），且没跑过免密分发（step 08/ssh_key），跳板机→节点无密钥信任
2. `SSHManager.copy_file_to_host` 对"非跳板机目标"的实现是：SFTP 传到跳板机 → 在跳板机上执行**原生 `scp`** 推向目标节点
3. 跳板机上的 scp 只能用跳板机自己的密钥（无密码可填），节点不认 → 三次密码提示后拒绝
4. 命令执行路径没有此问题：`get_connection` 走 paramiko `direct-tcpip` 隧道 + 节点密码认证，所以"命令能通、上传不通"

超越本 bug 的教训：
- **同一节点的两条通道可以认证方式不同**：命令走隧道（paramiko + 节点密码），上传走跳板机中转（原生 scp + 跳板机密钥）。排查"一半功能正常"的问题时，先确认两条路径的认证链是否真的一致，不要因为命令能通就排除认证问题
- **文件传输应复用命令执行的连接**：连接池里已有认证成功的隧道连接，`conn.put_file`（paramiko SFTP over 同一 channel）天然继承同一套认证，没必要另起一条依赖外部免密状态的路径
- **看代码注释判断状态是危险的**：原代码注释写着"免密配置完成后，直接使用 scp 即可"——这是在"已跑过免密分发"的前提下写的，但调用方从未保证该前提。隐式前提必须在使用处校验，或干脆设计成不需要前提

修复：① `base.py put_file` 补传节点密码（`_get_login_password`），与 `execute_on_host` 的认证取值对齐；② `copy_file_to_host` 优先走隧道连接的 `conn.put_file`，跳板机 scp 中转降级为回退路径（免密已配置的集群仍可用）。重跑 step_44：41 上传成功，两节点 16 卡 GPU Burn 全部 OK。

### 2026-09-11 step 22 卸载秒退 + .deb 当驱动执行（xihu-h800 集群，10.100.9.1）

现象：step 22 批量卸载旧驱动，pdsh 行 0.13 秒内 `exit_code=-1`、无任何 stderr，随后日志却打印"NVIDIA驱动卸载完成"；继续安装时报 `/tmp/nvidia-fabricmanager_590.48.01-2ubuntu1_amd64.deb: line 1: syntax error near unexpected token` `!<arch>`（ar 归档魔数被 bash 解析）。用户反馈：同样的卸载脚本在节点上手动执行完全正常。

因果链（两个独立 bug 在同一次运行里叠加）：
1. **pkill 自杀**：卸载脚本第一行 `pkill -9 -f nvidia-persistenced`。通过 SSH exec 执行时，脚本文本就是 bash 进程自己的命令行（`bash -c "<整个脚本>"`），`-f` 按完整命令行匹配，脚本文本里天然含有 `nvidia-persistenced` 字样 → bash 把自己 SIGKILL。通道无退出码关闭，paramiko 抛异常 → exit_code=-1、stdout/stderr 全空。手动在节点上跑没事，是因为交互式 shell 里这段文本不在任何进程的命令行里（每行单独执行）
2. **空输出误判成功**：`_uninstall_driver_batch` 的判定是 `"UNINSTALL_DONE" in stdout or "nvidia" not in stdout.lower()`——stdout 为空时后者为 True，把"脚本被杀、什么都没跑"判成"卸载完成"，节点带着旧驱动进入了安装阶段
3. **包配置错填**：`versions.yaml` 的 `nvidia_driver.local_file` 写成了 `nvidia-fabricmanager_590.48.01-2ubuntu1_amd64.deb`（与相邻的 `fabricmanager_local_file` 同值，典型的复制粘贴错位）。包管理器按文件名原样分发，安装命令 `chmod +x xxx.deb && xxx.deb -s --dkms` 把 deb 归档当 shell 脚本执行，`!<arch>` 是 ar 归档的魔数

超越本 bug 的教训：
- **`pkill -f` 在 SSH 通道里默认是自杀指令**：脚本文本就是 `bash -c` 的完整命令行，`-f` 按命令行匹配，脚本里**任何位置**出现过目标关键字（哪怕只是 `systemctl stop nvidia-fabricmanager` 这样的正常命令行）都会命中执行脚本的 bash 自身。修复不能用 `[n]xxx` 方括号技巧——它只能防止模式匹配到模式自身，防不了脚本其他行的同词（第一次修复就栽在这里：改完仍秒退，因为 systemctl 行里有完整关键字）。正确写法是按 PID 杀并跳过自身：`for pid in $(pgrep -f xxx); do [ "$pid" != "$$" ] && kill -9 "$pid"; done`，已在节点上复现验证
- **"结果为空"和"结果正确"必须区分**：验证脚本的判定逻辑要写成肯定式（必须看到 `UNINSTALL_DONE`），否定式（"没看到 nvidia 字样"）在脚本压根没跑完时同样为真。这和 is_configured 误报 True 是同一类病：异常路径的输出恰好落在成功判定的盲区里
- **"空列表继续走"的分支要区分成因**：`hosts_to_install` 为空既可能是"全都版本匹配"（成功）也可能是"卸载全失败被剔除"（失败），按同一分支返回 SUCCESS 会把失败洗白。同理 `所有节点都已安装正确版本` 这类 message 必须与实际成因核对
- **配置文件里语义相近的相邻字段是高危区**：`local_file` 和 `fabricmanager_local_file` 值相同纯属笔误，但没有任何机制发现"驱动安装包是 deb"这一矛盾。文件类型校验（驱动包应为 `.run`）应在 `_prepare_package` 入口拦截

修复：① step_22 卸载脚本的 pkill 改为 pgrep+PID 排除 `$$`；② 内核模块卸载改为 `rmmod`（`modprobe -r` 在模块文件已被清理、模块仍驻留内核时必然失效——本例中 610 驱动的模块文件已被用户手动清理，但模块仍在内存中，`modprobe -r` 报 not found 后被 `2>/dev/null || true` 静默吞掉，lsmod 一直不干净）；③ 卸载成功判定改为 `result.success and "UNINSTALL_DONE" in result.stdout`；④ `hosts_to_install` 为空时若存在卸载失败节点则返回 FAILED；⑤ versions.yaml 的 nvidia_driver.local_file 改回 `NVIDIA-Linux-x86_64-590.48.01.run`。

### 2026-09-11 step 06 format_disk=false 仍清盘 + mdadm create 报 Device or resource busy（xihu-h800 集群，10.100.9.1）

现象：配置 `storage_template.format_disk: false`，运行 step 06。日志先对 4 块 nvme 逐块执行了 zero-superblock / wipefs / sfdisk --delete / dd 清零头部 10MB（nvme0n1 上原有 LVM 卷 workdirvg-workdirlv 的 PV 头被抹掉），随后 `mdadm --create /dev/md0 --level=10` 失败：`mdadm: cannot open /dev/nvme0n1: Device or resource busy`，exit_code=2。最终"成功: 0/1"部署失败。

因果链（两个 bug 叠加，前者破坏数据、后者让流程失败）：
1. **format_disk 守卫放错了分支**：`_mount_raid` 只在"RAID 已存在且配置正确"时才检查 `not format_disk`（直接复用）；RAID 不存在时落入 else 分支**无条件执行**停旧RAID→卸载→wipe→dd 清盘，format_disk=false 形同虚设。要到第 10 步 mkfs/校验阶段才再看 format_disk——那时盘已经被清空了，"拒绝挂载"为时已晚。单盘路径 `_mount_single_disk` 早有"未格式化且 format_disk=false → 拒绝"的守卫，RAID 路径漏了
2. **清盘流程不认得 LVM**：`_unmount_device_partitions` 只处理文件系统挂载（umount + 清 fstab）。nvme0n1 上是 LVM 逻辑卷（dm 设备 workdirvg-workdirlv），无挂载点，umount 无从下手；内核 dm 层仍持有该盘 → mdadm --create 报 busy。更麻烦的是步骤 1 的 wipefs 已把 PV 头抹掉，`pvs`/`vgchange -an workdirvg` 全部 "not found"，规范释放路径失效，只能 `dmsetup remove workdirvg-workdirlv` 兜底（已在节点上验证有效）

超越本 bug 的教训：
- **破坏性开关的守卫必须在破坏动作之前**，而不是流程后段的"格式化开关"。凡是"先清场后施工"的流程，把守卫放在清场入口处检查一次；放在施工阶段等于允许"先毁掉再反悔"
- **同一开关在所有代码路径上语义一致**：format_disk=false 在单盘路径=拒绝破坏，在 RAID 路径却=照样清盘只是不 mkfs。用户对开关的理解只有一份，任何一条路径单独缩小语义都是事故。新加守卫后两条路径要对照测试
- **"设备占用"要分层排查**：umount 只管文件系统层，LVM(dm) / 多路径 / loop / 持有 fd 的进程都持有设备。lsblk 的 TYPE 列（lvm/mpath/loop）就是占用来源清单；mdadm 报 busy 而 lsblk 无 MOUNTPOINT 时，先看 dm
- **元数据被清后，规范工具会"失明"**：PV 头被 wipefs 抹掉后 pvs/vgs/vgchange 都看不见该 VG，但内核 dm 设备还在。清理工具链要带兜底路径（dmsetup remove -f），不能假设规范命令一定能看到要清理的对象

修复：① `_mount_raid` 重建分支入口加 format_disk 守卫：RAID 不存在/不匹配且 format_disk=false 时直接拒绝，报错信息说明"重建会清空全部成员设备数据"；② 新增 `_release_lvm_on_device`：lsblk 找 lvm 类型 dm 子设备 → 卸载其挂载并清 fstab → `vgchange -an <vg>`（PV 元数据完好时）→ 复查残留后 `dmsetup remove -f` 兜底（PV 头已丢失时），在 wipe 之前对每块成员盘调用；③ 回写陷阱索引 2 行。

续（同日，新节点 10.100.9.3，LVM 自动激活竞态）：上述修复部署后对 .3/.7/.8 重跑 step 06（format_disk=true）。.7/.8 成功；.3 失败——释放逻辑当时确实生效了（日志中 lsblk 已无 dm 子设备），但 `mdadm --create` 仍报 `super1.x cannot open /dev/nvme4n1: Device or resource busy`。事后检查：分区 p1/p2 和两个 dm 设备（nfsvg-nfslv、workdirvg-workdirlv）全部"复活"。

根因是释放与清盘之间的**竞态**：`_wipe_devices` 原来只对盘本身 `wipefs -a`、`dd` 只清盘头 10MB——nvme4n1p2（workdirvg 的 PV，位于 4.9T 偏移处）的 LVM2_member 签名没有被清掉。清盘过程中 wipefs/dd/sfdisk 的 udev 事件触发 LVM 自动激活（`pvscan --cache -aay`），扫到 p2 上完好的 PV 签名 → workdirvg 被重新拉起 → dm 占住磁盘 → 分区在内核里删不掉 → mdadm 独占打开失败。验证方式：手动释放后 `wipefs -a /dev/nvme4n1*`（输出显示 p2 偏移 0x218 处的 LVM2_member 签名被擦除）→ `partx -d` → 裸盘 → mdadm --create 成功。

超越本 bug 的教训：
- **清除"签名"要全覆盖，清除"状态"要防复活**：释放 dm 是清状态，但状态可以随事件被重建，重建的燃料是磁盘上的签名。只清盘头（dd 10MB）对深处分区的 PV 头无效；wipe 必须枚举全部子设备（`wipefs -a 盘*`）
- **udev 是隐形输入**：块设备上的每个写操作都会触发 udev 事件，事件处理器（LVM 自动激活、multipath、mdadm 增量装配）会在你不知道的时刻改状态。"释放→操作"之间任何时刻都可能被第三方重新占用，破坏性操作前必须重新验证（verify-before-act），重试循环直到收敛
- **partprobe 不是删除分区的工具**：它只重新读取分区表，对仍被占用的分区静默无效；强制内核丢弃分区表项要用 `partx -d`

修复（续）：④ `_wipe_devices` 在 zero-superblock 之后增加 `wipefs -a {dev}*`（覆盖全部分区+盘本身的 PV/fs/GPT 签名），sfdisk --delete 之后增加 `partx -d`；⑤ 新增 `_ensure_device_released(host, device)`：以 `lsblk -ln` 检查设备无任何子设备，发现残留（含 swap 分区）则重跑 释放+清签名+partx -d，最多 3 次重试收敛，仍失败则拒绝 mdadm create；在 `_mount_raid` 创建 RAID 前对每块成员盘调用。.3 已按同序列手动修复（RAID10 4/4 UUUU、14T ext4 挂载 /ssd、fstab/initramfs 已配）。

### 2026-09-12 step 26 重写：RDMA rail 统一命名缺持久化 + 校验永假（xihu-h800 集群，10.100.9.3/.7/.8）

背景：12 台节点分 3 种机型（ens / enp / enp 异类 .9），开机默认枚举跨机型不一致——同号不同 rail（.1 的 mlx5_0=rail5、.3 的 mlx5_0=rail6、.9 的 mlx5_0=rail0），旧版 step 26 按"当前序号+速率"排序改名，语义上无法达成"同号即同 rail"；且 `rdma dev set` 只写运行时、无任何持久化（全集群无 udev 规则/unit/cron），旧版 `execute()` 无条件 `success=True`、脚本 `|| true` 吞错、`is_configured` 见到任何 `mlx5_N` 即认为已配置。集群上还有前人手工改名的半成品残留（.4/.5/.6 的 `mlx5_orig5_x`、.11/.12 的 `mlx5_tmp2`）。

症状（重写过程中自己踩到，测试期拦下）：
1. .7 首次真实执行：改名全部成功，校验却 8 个 `RAIL_FAIL netdev= ip=` 全空——校验 awk 用 `$2==l` 与 `"mlx5_0/"` 全等比较，而 `rdma link show` 的 `$2` 实际是 `mlx5_0/1`（带端口后缀），永假。改 `$2 ~ "^mlx5_$rail/"` 后全 RAIL_OK。
2. CLI 首跑 .3/.8 装齐了脚本+unit，.7 却什么都没装——.7 此前被手工测试改过名，`is_configured` 只查命名结果即返回 True，框架 `skip_if_configured` 跳过该节点，持久化缺失被掩盖（重启即丢名）。修复：`_verify_host` 增加 `test -x 脚本 && systemctl is-enabled unit` 双条件，命名+持久化齐全才算已配置。

超越本 bug 的教训：
- **运行态改名类状态，"当前正确"≠"已配置"**：没有持续性保障（unit/脚本）的正确结果，重启后归零。幂等检查必须把"结果"和"达成结果的手段"都纳入目标状态
- **持久化机制选型要看竞态**：udev 逐设备 rename（`SUBSYSTEM=="rdma", ATTR{rename}=`）规则本身持久，但开机默认枚举循环占名（rail5 默认叫 mlx5_0 而 rail0 默认叫 mlx5_5），udev 并行处理事件时循环换名随机失败；systemd oneshot 等设备/IP 齐了再两阶段（全腾位→落位）是确定性的
- **自愈优于快照**：节点脚本每次运行按 IP（`10.100.<rail>.<node>` 规划）重新推导 rail，而非沿用部署时写死的映射——重启后枚举变化、换卡、新机型都不会破坏收敛；IP 是比网卡名表更普适的锚点（.9 的 enp 命名不在任何名表内）
- **k8s 节点安全边界**：无 rail 口的节点（如 10.100.11.11，cilium/bond0 环境）发现后直接跳过、零写入；RDMA 设备名与 netdev 名是两个命名空间，改前者不碰后者，不影响 k8s 数据面

修复：step 26 整体重写（发现程序收集 dev/netdev/IP/PCI → IP 推导 rail + 名表交叉校验 → 自愈脚本 + systemd oneshot 持久化 → RAIL_OK/FAIL 强校验）；.3/.7/.8 已执行验证（mlx5_0..7 ↔ rail0..7 一一对应、unit enabled），.11（k8s 节点）安全跳过。

## 修改原则

1. **防覆盖**: 修改配置文件时，先检查已存在的内容，只追加/修改必要的部分，不做全量覆盖
2. **先备份**: 修改关键系统文件（/etc/exports, /etc/fstab等）前先备份
3. **验证闭环**: 每个操作后验证结果（mountpoint验证挂载、grep验证清理等），不做"发射后不管"
4. **mode与子选项联动**: `is_configured()` 不能只看mode，必须检查子选项（如 keep.lock_version）
5. **源密钥一致性**: SSH免密的源密钥必须从跳板机生成并分发到所有节点，所有节点共享同一密钥对
6. **is_configured 精确匹配**: echo 标记用无歧义词（`yes`/`no`），用 `==` 精确匹配，禁止子串匹配（`"found" in "not_found"` 是 True！）
7. **配置字段兼容**: ConfigLoader 解析 `node_batch` 的 `storage` 和 `storage_template` 两种写法，`auth` 和 `auth_template` 同理
8. **apt purge 通配符风险**: 批量 `apt-get purge 'libcuda*'` 会误伤驱动的 `libcuda1` 用户态库,破坏 nvidia-smi 等依赖它的组件。`.run` 安装的包不走 dpkg,apt purge 对它无效但会误伤 apt 装的同名包。卸载 toolkit 用官方 `cuda-uninstaller`,不要用 apt 通配 purge
9. **sed 子串陷阱**: `sed 's|CUDAPATH ?= /usr|...|'` 中 `/usr` 是 `/usr/local/cuda` 的前缀子串,会误匹配后者的前半段。做 sed 替换前先确认目标串不是其他串的子串,或改用更精确的匹配锚定
10. **is_configured 的 True 语义必须唯一**: True 只表示"目标状态已达成"或"明确无需动作"（如功能未启用）。"找不到服务器""检查异常""无法判断"一律返回 False——让步骤走执行路径，把问题以 WARNING/SKIPPED 形式暴露在日志里，而不是静默吞掉（来源：2026-08-21 NFS 事故）
11. **新配置字段必须有消费方**: ConfigLoader 解析了但不被任何运行时逻辑使用的字段（如曾经的 `nfs.server`、`SSHKeyConfig.private_key/public_key`），要么补上消费逻辑、要么删掉。留着它等于给未来的配置错误埋雷
12. **上传与命令同通道**: `put_file`/文件传输必须复用命令执行的隧道连接和认证（`conn.put_file`），不得依赖"跳板机上原生 scp"这类需要额外前提（免密分发）的旁路；调用方传认证参数时密码/密钥/用户名要与 `execute_on_host` 完全对齐（来源：2026-09-07 上传事故）
13. **SSH 通道内 pkill -f 必须防自杀**: 远程执行的多行脚本中，`pkill -f <模式>` 的模式串若出现在脚本文本里（bash -c 的命令行=脚本文本），会把执行脚本的 bash 自己杀掉，表现为 exit_code=-1、stdout/stderr 全空的秒退。一律写 `[x]模式` 方括号形式；脚本结尾的验证标记用肯定式判定（必须看到标记），禁止"没看到 X 就算成功"（来源：2026-09-11 step 22 事故）
14. **破坏性开关的守卫必须在破坏动作之前且覆盖全部路径**: wipefs/dd/mkfs/mdadm create 这类不可逆操作的开关（如 format_disk=false）必须在进入清场流程前拦截，且单盘/RAID 等所有代码路径语义一致；"设备不干净"时先分层释放占用（挂载→LVM/dm→兜底强制移除）再清盘（来源：2026-09-11 step 06 事故）。"能否交给 mdadm"以独占打开能否成功为准，占用来源还要算上惰性卸载（`umount -l`）之后仍被内核持有的文件系统（如 NFS 导出目录），这类引用在 lsblk / holders / fuser 里都看不到；预检放在清盘之前（2026-12-29）
15. **"已配置"必须包含持续性保障**: 对依赖重启后重建的配置（RDMA 改名、开机自愈脚本、systemd unit），`is_configured` 只查当前结果不算完成——脚本/unit 的存在性属于目标状态的一部分，否则"手工/部分达成结果"的节点会被幂等跳过，重启后状态丢失（来源：2026-09-12 step 26 事故）
16. **运行态改名必须有自愈来源**: 改名/改号类操作（RDMA 设备、网络接口）不要硬编码"当次发现的映射"，持久化脚本每次运行时按稳定锚点（如 IP 规划）重新推导目标——重启后枚举顺序变化、换卡、机型差异都不会破坏收敛；校验用正则前缀匹配而非与带后缀的实际值全等（`$2` 是 `mlx5_0/1`，与 `mlx5_0/` 永不相等）（来源：2026-09-12 step 26 事故）
17. **配置读取方式必须与数据结构一致，读不到要显式暴露**: 配置对象是 dict 就用 `.get()`，是 dataclass 才用 `getattr()`——对 dict 做 getattr 会静默返回默认值，让显式配置（`keep.lock_version: true`）整体失效且无任何报错（step 16 锁定从未执行，2026-10-19 修复）。配套要求：阈值类常量（如 openssh 的 MIN_SAFE_VERSION）优先从 versions.yaml 读，类常量只做兜底；远程命令的 stderr/退出码必须落日志，不允许只靠"事后复检"反推成败（step 4 升级失败无日志可查）
18. **"锁定当前状态"类步骤的校验锚点是运行态而非配置文件**: 内核锁定（step 16）这类"把当前运行状态固化"的步骤，`is_configured` 必须比较配置锚点与运行态（GRUB 锁定版本 == uname -r）——只看"配置写了没有"会在内核升级后放过不一致，重启回退旧内核导致驱动模块加载失败（2026-10-19 修复）
19. **要发到远端执行的配置值：先展开占位符再判绝对路径，解析不了就加载期报错**: `${work_dir}/x` 不以 `/` 开头，会被当成相对路径拼上控制机的项目根目录，然后原样发到客户节点执行。占位符必须在 `isabs` 判断之前展开；引用了未配置的字段、或展开后残留 `$`，一律报错。这是原则11"新配置语法必须有消费方"在取值层面的延伸（来源：2026-11-29 `${work_dir}` 把控制机路径写到客户节点上）
20. **检查类步骤要满足三条：能跑、不冤枉健康集群、失败必有原因**: 只读检查和每次都要跑的测试步骤设 `skip_if_configured = False`，否则被幂等机制整步跳过（原则10 的另一面）——"工具已安装 / 产物已存在"不等于"这次已经检查或测试过"（2026-12-22 step 40 / 42 / 43 补充）；判定用的启发式规则必须拿真实集群验证，不能把正常拓扑（rail 卡之外另有单独编号的卡）判成异常；每条差异/告警落日志，只报"失败"等于没报（来源：2026-12-01 step_00 激活后连续暴露的三个问题）
21. **解析外部命令输出的代码，必须拿真实输出写过测试**: nvidia-smi 的 PCI 地址形态、`nvlink --status` 的输出、各内核的 rate 文本，都和代码注释里写的"典型格式"不一样。照想象中的格式写解析不会报错，只是永远读不到数据；而这类失败在日志里表现为"设备没有 NUMA 节点 / 没有 NVLink"，很像真故障。不确定格式时去节点上只读看一眼，或参考 aicloud-platform 里已经在真实集群上跑过的实现（来源：2026-12-01 gpu_topo_checker 两个解析 bug）
22. **远程命令没执行（建连失败）不能当成执行结果处理**: `exit_code=-1` 且 stderr 是"无法建立SSH连接"表示命令根本没跑，和"命令跑了但输出为空/失败"是两回事。凡是根据输出做推断的代码（有没有 GPU、文件在不在）必须先区分这两种情况，否则会把连接问题误报成业务结论；建连失败的原因要跟着结果走并落部署日志（来源：2026-12-11 step 41 的"无GPU，跳过测试"）
23. **测试的成败以输出里的有效数据为准，并由各分项汇总结算**: 退出码为 0 不代表得到了可用的结果（程序可能带着报错结束、输出残缺），所以每个测试步骤都要写明"怎样算有结果"，再由所有分项的结果汇总结算成败，不能在函数末尾写死成功。解析外部输出时，列的含义从输出自身的表头读，不按固定位置取数（来源：2026-12-22 step 42 恒返回成功、NCCL 结果表列数随原语变化）
24. **远程命令先读完输出、再取退出码**: `exec_command` 之后先 `recv_exit_status()` 再读输出，输出一旦超过 SSH 通道窗口（paramiko 默认 2 MB）就会和对端互相等待，命令永远不返回；stdout 和 stderr 还必须同时读。任何新写"执行命令"的代码都要走 `SSHConnection._read_command_output()`（来源：2026-12-23 GPU Burn 读回 6.5 MB 日志卡死）
25. **预编译的工具在运行前先自检"能不能加载、支持什么"**: 二进制依赖的库、所需的架构、硬件是否支持某种参数，都应当在循环之外检查一次并把原因说清；否则同一个错误会在每张卡、每种参数上重复出现，真正的原因淹没在上百条相同的告警里。预编译工具自带的运行库可以作为离线环境的补充来源，但要配置化、放在工具目录里，不改动节点的系统库（来源：2026-12-23 cublasMatmulBench 在 CUDA 13 节点上缺 libcublasLt.so.12、A100 误测 FP8）
26. **同一个测试读到多份结果文件时，按归属选择，不按遍历顺序**: 共用的结果目录里同时有不同节点、不同时期的文件；"最后遍历到的"或"最先遍历到的"都不是归属规则，顺序一变结论就变。用文件名里的事实（主机名）判断归属，采集和分析两头都做；不带主机名、认不出归属的文件（如 2026-12-24 之前 cuBLAS 的每卡原始文件）不能当作权威数据（来源：2026-12-23 节点改名前的旧文件把本次的 GPU Burn、NCCL 结果覆盖）。测试步骤在共用目录里边写边读的临时文件同理，文件名里要带主机名，否则各节点并行时读到的是别人写的数值（来源：2026-12-24 步骤 40 的每卡日志，两台节点同时测试时一台读到了另一台的算力）
27. **实测值超过理论峰值，先怀疑理论值取错**: 理论值要按实测项实际使用的执行单元取（FP64 矩阵乘走 FP64 Tensor Core，不是向量峰值），不能用另一条路径的峰值；利用率超过 100% 时必须能解释（来源：2026-12-23 A100 cuBLAS FP64 "占理论峰值 200%"）
28. **不参与判定的指标也要做一致性检查，测试过程不稳定要在报告里说明**: 只记录的指标（STREAM 的 Copy / Scale、各卡的明细）不能只放一个数：和同类的指标明显不一致（Scale 远低于 Copy）、多次运行的耗时相差好几倍，都要在报告里指出来并给出下一步建议；否则看报告的人无从判断数值是否可信（来源：2026-12-23 A100 节点 STREAM 运行不稳定）
29. **需要重启才生效的配置，把"已写入"和"已生效"分开判断，生效与否看运行态**: `is_configured()` 只在配置真正生效时返回 True；配置已全部写入、只差一次重启时，步骤算成功并提示需要重启，`waiting_for_reboot()` 返回 True，step 99 把这种节点记为告警而不是失败。"生效"要核对运行态（实际预留的内存、抓取内核是否加载、服务是否在运行），不能看启动参数或配置文件里的字样——`crashkernel=1G-:0M` 写在参数里但一个字节也没有预留（来源：2026-12-23 step 35；aicloud-platform 在 DGX 出厂镜像上的假成功）
