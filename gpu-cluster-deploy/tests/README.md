# tests/

离线单元测试：只跑本机代码，SSH 和外部命令全部用 mock 或临时目录替代，**不连任何集群，也不往节点写东西**。

## 怎么跑

```bash
bash test.sh                                  # 全量，退出码 0 表示全部通过

pytest tests/test_hosts_parser.py -v          # 单个文件
pytest tests -k "work_dir or placeholder"      # 按用例名筛
pytest tests --tb=short --durations=10         # 排查失败：精简堆栈 + 最慢的 10 个用例
```

直接用 `pytest` 之前先 `source .venv/bin/activate`。pytest 不在 `requirements.txt` 里，新环境要先装：`uv pip install pytest`。

两点约定：

- `test.sh` 在临时目录里启动 pytest。项目代码一被 import 就会在**当前目录**的 `logs/` 下建一对空的日志文件，从项目根目录直接跑 `pytest` 会把它们留在正式日志目录里。
- `pytest.ini` 只收集 `tests/`，并且单个文件导入失败时不中止整轮（仍返回非零退出码）。

## 改了哪块代码，跑哪个测试

| 测试文件 | 覆盖的代码（路径相对于 `src/`） |
|----------|-----------|
| `test_config_loader.py` | `config_loader.py`：集群/版本配置解析、`${work_dir}` 占位符、`device_consistency_check`、无跳板机的 DIRECT 模式 |
| `test_batch_config.py` | 批量节点配置：hosts 内容 / 模板生成 / 节点覆盖；`format_disk` 默认值 |
| `test_hosts_parser.py` | `utils/hosts_parser.py`：hosts 内容解析、生成、与独立节点合并 |
| `test_config_check.py` | `steps/base.py` 的"已配置就跳过"机制（`is_configured` / `skip_if_configured` / `run`） |
| `test_device_check.py` | step 00：设备一致性比对、编号检查、GPU 拓扑检查、修复建议 |
| `test_network_modules.py` | `network/` 的配置模型、`rdma_detector`（RoCE 网卡筛选）、带宽测试与三轮测试的数据结构 |
| `test_connectivity_checker.py` | step 0b：连通性检查与报告 |
| `test_roce_ping_tester.py` | step 0c：RoCE ping 测试器与报告结构 |
| `test_ssh_manager.py` | `ssh_manager.py`：结果对象、初始化、连接与关闭（paramiko 全部 mock） |
| `test_connect_failure.py` | SSH 连不上节点时：原因进结果和日志、节点的 `private_key` 从跳板机取回、不再把"连不上"报成"无GPU"（`ssh_manager.py` + `batch_executor.py` + `steps/base.py` + step 41） |
| `test_batch_executor.py` | `batch_executor.py`：批量执行、pdsh 命令拼装 |
| `test_package_manager.py` | `package_manager.py`：下载、断点续传监控、校验和（下载用假进程，不出网） |
| `test_sudo_strategy.py` | sudo 包装策略：root 不包、非 root 包、命令转义 |
| `test_kdump_step.py` | step 35：kdump 的配置过程与生效判定、`versions.yaml` 的 `kdump` 段、最终验证对"只差重启"的处理；发到节点上的脚本在本机的 sh / bash / dash 里真实执行一遍（`step_35_kdump.py` + `config_loader.py` + `utils/kdump_spec.py` + `step_final_verification.py`） |
| `test_disk_mount_step.py` | step 06：RAID0 / RAID1 / RAID5 / RAID10 创建时发出的命令、已配置检查、后置检查；节点上的 RAID10 不能被当成配置里的 RAID1；清盘之前的成员盘独占打开预检（被占用时一块盘都不动、列出占用来源、提示惰性卸载），探测命令在本机真实执行（假节点，不连机器；`step_6_disk_mount.py` + `models/cluster.py`） |
| `test_connectivity_step.py` | step 0a：节点上只发一条查询命令且不经过 sudo、登录用户与部署用户分别探测、登录失败 / 空输出 / 标记不匹配时的判定、每次都执行、登记与分类（假的 ssh_manager，不连机器；`step_0a_connectivity_test.py`） |
| `test_cli.py` | `--new-cli` 的执行控制器、结果对象、进度报告 |
| `test_module_manager.py` | 模块化框架：注册表、管理器、执行计划、步骤适配器 |
| `test_bench_parsers.py` | `utils/bench_parsers.py`：STREAM / cuBLAS / NCCL-Tests / sysbench / GPU-Burn 输出的解析与判定（样本含节点上的真实日志） |
| `test_test_steps.py` | 性能测试步骤 40 到 47：发出了哪些命令、怎样判定成败（假节点，不连机器）；测试步骤在工具已安装时也必须执行；`--step` 指定步骤的阶段登记；cuBLAS 缺 CUDA 12 运行库时的处理；步骤 47 的采集与出报告 |
| `test_report.py` | 性能测试报告：理论值与验收线、硬件信息解析、实测值逐项对比的结论、客户口径的报告（与参照数据的比较与容差、工具里记录的参照数据、单台节点、适用范围、开关）、Markdown / HTML 排版、采集目录和压缩包（含越界路径检查） |
| `test_large_output.py` | SSH 命令输出超过通道窗口（2 MB）时不死锁：先读输出再取退出码 |
| `test_cuda_version.py` | step 24 的 CUDA 版本匹配（按主版本.次版本）；GPU Burn 档位开关（配置项和 `--gpuburn-modes`） |
| `integration/` | 模块化框架的完整流程、批量配置的端到端加载 |

## 写新测试

- 文件放 `tests/` 下，命名为 `test_*.py`；`unittest` 和 `pytest` 两种风格都可以，现有文件两种混用。
- 凡是要连机器的调用都 mock 掉。解析外部命令输出的代码，用节点上的**真实输出**做夹具（格式和注释里写的"典型格式"经常不一样，见 `ARCHITECTURE.md` 修改原则 21）。
- 修了 bug 要配一个能复现它的用例，否则下次还会踩。
