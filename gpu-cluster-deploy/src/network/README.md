# src/network/

给 `src/steps/` 里的步骤调用的**库**（被 import，不是独立程序）。入口是步骤的 `--step ID`，不直接运行这里的文件。

## 模块与调用方

| 模块 | 做什么 | 谁在用 |
|------|--------|--------|
| `device_discovery.py` | 逐节点发现 RDMA / 以太网 / GPU / NVMe 设备（只读） | 00（经 `device_checker`） |
| `device_checker.py` | 跨节点一致性比对：缺失、多余、编号缺口；容忍级别 | 00 |
| `gpu_topo_checker.py` | GPU 的 NUMA 节点、同 NUMA 的 RDMA 设备、NVLink 对端 | 00 |
| `fix_suggestions.py` | 按差异生成修复建议文本（只生成，不执行） | 00 |
| `connectivity_checker.py` | 节点间 ping、DNS、HTTP | 0b |
| `rdma_detector.py` | 发现 RDMA 设备；按速率分组并选出最快的 RoCE 网卡 | 0c |
| `deployment_verifier.py` | 测速前检查节点状态（工具、nvidia-smi、磁盘） | 0c |
| `roce_ping_tester.py` | RoCE 网卡两两 ping | 0c |
| `ibandwidth_tester.py` | 跑一对网卡的 `ib_write_bw` | 0c |
| `three_phase_tester.py` | 三轮配对策略（相邻 / 错位 / 异常定位）与报告 | 0c |
| `ip_resolver.py` | 查节点网卡 IP、解析主机名 | 34 |

## step 0b：网络连通性检查

```bash
python src/main.py --config config/cluster-xxx.yaml --step 0b
```

每次都执行，不依赖 `network:` 配置，永远不会让部署失败；报告落在 `reports/network_check_<时间>.md`。

## step 0c：RDMA 带宽测试

```bash
python src/main.py --config config/cluster-xxx.yaml --step 0c
```

流程：节点状态检查 → 选出最快的 RoCE 网卡 → RoCE ping → 三轮 `ib_write_bw`。

- **会在节点上起 `ib_write_bw` 进程，不是只读操作。** 节点上要有 `ib_write_bw`（perftest 包）和 `ibstat`。
- **只测速度最快的 RoCE 网卡**。速率以 `ibstat` 为主源，多端口设备取速率最高的 RoCE 口；日志会打出各速率的网卡数量，以及未纳入测试的设备。
- **判定阈值必须和网卡线速一致**：`network.compute.theoretical_bandwidth_gbps`。不配 `compute` 段时默认按 400 判定，网卡是 200G 的话必须显式写 200，否则全部被判为不达标。

## 已知情况

- `src/cli/network_test_cli.py` 是 step 0c 的一层独立包装，有几个问题（`--config` 只接受不带目录的文件名、用主机名而不是 IP 连节点、`--rounds` 和 `--skip-deployment-check` 不生效）。优先用 `--step 0c`。
- 包里混用两种导入方式：`from src.network.x import ...` 和把 `src/` 加进 `sys.path` 后的 `from network.x import ...`，同一条调用链要用同一种。步骤文件里沿用该文件已有的写法。
- 解析逻辑踩过的坑（PCI 地址格式、NVLink 输出格式、网卡编号检查）记录在 `ARCHITECTURE.md` 的 step_00、step_0c 章节。
