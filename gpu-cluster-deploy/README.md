# GPU Cluster Deploy

GPU 集群环境自动化部署工具：通过跳板机批量配置内网节点（系统配置、磁盘、网络、GPU 驱动栈、NFS），并做设备一致性检查和性能测试。

## 文档导航

| 想了解什么 | 看哪里 |
|-----------|--------|
| 配置文件怎么写（集群、版本、安装包、路径） | [config/README.md](config/README.md) |
| 有哪些部署步骤、怎么加新步骤 | [src/steps/README.md](src/steps/README.md) |
| 网络检查与 RDMA 带宽测试 | [src/network/README.md](src/network/README.md) |
| `--new-cli` 模块化框架 | [src/deployment/README.md](src/deployment/README.md) |
| 怎么跑测试、改了代码该跑哪个测试 | [tests/README.md](tests/README.md) |
| NCCL 环境变量调优 | [docs/nccl-tuning.md](docs/nccl-tuning.md) |
| 设计约束、踩过的坑、事故复盘 | [ARCHITECTURE.md](ARCHITECTURE.md) |

## 快速开始

```bash
# 1. 安装依赖
uv venv && source .venv/bin/activate && uv pip install -r requirements.txt
uv pip install pytest                        # 跑测试用

# 2. 配置
#    config/cluster-<名字>.yaml   跳板机、节点、存储（从 cluster_batch_example.yaml 复制）
#    config/versions.yaml         驱动 / CUDA 版本和安装包位置

# 3. 运行：在 run.sh 里改 NODE= 和要执行的步骤行，然后
bash run.sh
```

也可以直接执行：

```bash
python src/main.py --config config/cluster-xxx.yaml --step 26 --step 27
```

## 命令

```bash
python src/main.py --config config/cluster-xxx.yaml --step 26 --step 27   # 指定步骤（可重复写多个）
python src/main.py --config config/cluster-xxx.yaml --phase 5              # 指定阶段（可重复写多个）：0-6 配置，7 最终验证，8 性能测试，9 性能测试报告
python src/main.py --config config/cluster-xxx.yaml                        # 都不带：按阶段 0-6 全量部署，结束后跑最终验证；性能测试和报告不含在内
python src/main.py --config config/cluster-xxx.yaml --dry-run              # 只加载配置并打印摘要，不连机器
python src/main.py --config config/cluster-xxx.yaml --report-only          # 只根据配置生成报告
python src/main.py --config config/cluster-xxx.yaml --step 47 --report-audience customer  # 性能测试报告用客户口径（默认是内部口径），只测一台节点也能出报告
# 客户口径改用以前的测试数据作参照（可给多个）；不指定时用工具里记录的 A100 参照数据
python src/main.py --config config/cluster-xxx.yaml --step 47 --report-audience customer --report-baseline report/bundle_1.tar.gz --report-baseline report/bundle_2.tar.gz
python src/main.py --config config/cluster-xxx.yaml --log-level DEBUG --log-dir logs
bash test.sh                                                               # 离线单元测试
```

步骤 ID 见 [src/steps/README.md](src/steps/README.md)，其余参数见 `python src/main.py --help`。

直接执行时要像 `run.sh` 那样先激活 `.venv` 并设置 `PYTHONPATH=$(pwd)`。每次运行都会先加载配置、连跳板机、对所有节点做连通性检查，然后才执行步骤。

## 目录结构

```
gpu-cluster-deploy/
├── run.sh / test.sh        # 部署入口 / 测试入口
├── config/                 # 集群配置、软件版本、执行计划
├── src/
│   ├── main.py             # 入口：加载配置、连跳板机、按 --step / --phase 执行
│   ├── config_loader.py    # YAML → 配置对象
│   ├── ssh_manager.py      # SSH 连接池、跳板机、文件传输
│   ├── batch_executor.py   # 批量执行（SSH / pdsh）
│   ├── package_manager.py  # 安装包下载、分发、校验
│   ├── steps/              # 各部署步骤
│   ├── network/            # 设备发现、一致性检查、RDMA 测试（给 steps 调用）
│   ├── deployment/ cli/    # --new-cli 模块化框架及其 CLI
│   └── models/ utils/      # 数据模型、日志、hosts 解析
├── tests/                  # 离线单元测试
├── docs/
├── logs/ reports/          # 运行产物
└── ARCHITECTURE.md         # 设计约束与踩坑记录
```

## 注意事项

- **格式化磁盘**：`format_disk` 默认 `false`，要格式化必须显式写 `true`。2026-12-01 之前 `storage_template` 不写时默认是 `true`，依赖这一点的旧配置要补上 `format_disk: true`。见 [config/README.md](config/README.md)。
- **需要重启的步骤**（02b、20、21、22、28）：工具不会自动重启，执行后要人工重启节点。
- **会改动节点状态且没有预览的步骤**：06 磁盘、0e 禁止密码登录、26 RDMA 改名。0c 和 40 到 46 会在节点上跑测试程序。47 只读取测试结果，在控制机上生成报告。
- **只读的步骤**：0a 节点连通性测试（只登录节点执行一条查询命令）、00 设备一致性检查（读取 `/sys` 和 `nvidia-smi` 的查询结果）。它们不写节点上的文件、不装软件、不使用 sudo；SSH 登录本身会照常记入节点的登录日志。
- **步骤 ID 写错**会在连集群之前报错，并列出可用 ID。
- **"部署成功"不等于配置生效**：先看 `logs/` 里的日志，再按 [ARCHITECTURE.md](ARCHITECTURE.md) 的"陷阱速查索引"排查。
- `logs/` 下每次运行生成一对 `deploy_<时间>.log` / `.jsonl`；进度报告是 `logs/progress_report.json`，HTML 报告是 `logs/deployment_report.html`。

## 系统要求

- 控制节点：Python 3.8+，能连到跳板机。
- 目标节点：Ubuntu 22.04（推荐），SSH 可用，root 或 sudo 权限；RDMA 测试需要 `ib_write_bw` 和 `ibstat`。

## 许可证

MIT License
