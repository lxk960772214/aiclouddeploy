# NCCL 环境变量调优

步骤 45（NCCL 多节点测试）运行时会自动设置一组 NCCL 环境变量：`NCCL_IB_HCA` 取各节点都有的 IB/RoCE 设备；`NCCL_IB_GID_INDEX` 和 `NCCL_IB_TC` 按网络类型取值（InfiniBand 用 0 / 0，RoCE 用 3 / 106）；其余通用项固定为 `RETRY_CNT=7`、`TIMEOUT=23`、`QPS_PER_CONNECTION=4`、`GDR_LEVEL=3`、`MAX/MIN_NCHANNELS=16`。代码在 `src/steps/step_45_nccl_multinode.py`。

下面是各参数的含义，以及按实际硬件手动调整的建议。

### 关键参数说明

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `NCCL_IB_GID_INDEX` | IB=0, RoCE=3 | GID表索引。纯IB用0；RoCE需通过 `show_gids` 查找匹配IP的索引 |
| `NCCL_IB_TC` | IB=0, RoCE=106 | Traffic Class。纯IB用0；RoCE无损网络用160，有损用106 |
| `NCCL_IB_HCA` | 自动检测 | 使用的IB设备列表，只纳入link_layer=infiniband且最高速率的设备 |
| `NCCL_IB_QPS_PER_CONNECTION` | 4 | 每连接的QP数。多IB卡机器设4可提升带宽；单IB卡建议1-2 |
| `NCCL_NET_GDR_LEVEL` | 3 | GPUDirect RDMA级别。仅专业卡(A100/H100/B200)支持，消费级卡(RTX系列/V100)设0 |
| `NCCL_MAX_NCHANNELS` | 16 | 最大通道数。多IB卡机器可设16；单IB卡建议去掉让NCCL自动选择 |
| `NCCL_MIN_NCHANNELS` | 16 | 最小通道数。同MAX_NCHANNELS |

### 单高速网卡场景

如果每台机器只有 **1张IB卡**（如单口200Gb/s NDR），建议注释掉以下参数，让NCCL自动选择：

```bash
export NCCL_IB_DISABLE=0
export NCCL_IB_HCA=mlx5_0:1
export NCCL_IB_GID_INDEX=0
export NCCL_IB_TC=0
export NCCL_IB_RETRY_CNT=7
export NCCL_IB_TIMEOUT=23
# 以下参数单IB卡建议注释，使用NCCL默认值：
# export NCCL_IB_QPS_PER_CONNECTION=4    # 单IB卡设1或2即可
# export NCCL_NET_GDR_LEVEL=3            # 消费级卡(V100/RTX)必须设0
# export NCCL_MAX_NCHANNELS=16           # 单IB卡不需要固定16通道
# export NCCL_MIN_NCHANNELS=16
export NCCL_SOCKET_IFNAME=eth0
export NCCL_DEBUG=WARN
export NCCL_CHECKS_DISABLE=1
```

### 多IB卡场景

8张400Gb/s IB NDR（如H100典型配置）：

```bash
export NCCL_IB_DISABLE=0
export NCCL_IB_HCA=mlx5_0:1,mlx5_10:1,mlx5_3:1,mlx5_4:1,mlx5_5:1,mlx5_6:1,mlx5_8:1,mlx5_9:1
export NCCL_IB_GID_INDEX=0
export NCCL_IB_TC=0
export NCCL_IB_RETRY_CNT=7
export NCCL_IB_TIMEOUT=23
export NCCL_IB_QPS_PER_CONNECTION=4
export NCCL_NET_GDR_LEVEL=3
export NCCL_MAX_NCHANNELS=16
export NCCL_MIN_NCHANNELS=16
export NCCL_SOCKET_IFNAME=ens19f0np0
export NCCL_DEBUG=WARN
export NCCL_CHECKS_DISABLE=1
```

### NCCL_NET_GDR_LEVEL 与 GPU 型号

| GPU 型号 | GPUDirect RDMA | 推荐值 | 说明 |
|----------|---------------|--------|------|
| H100 / H200 | 支持 | 3-5 | PCIe 5.0，GDR成熟度高 |
| A100 / A800 | 支持 | 3 | PCIe 4.0，GDR成熟 |
| B200 / B100 | 支持 | 3-5 | Blackwell架构 |
| V100 | 支持（不稳定） | 2 | 需ConnectX-5+，建议从2开始 |
| RTX 5090 / 4090 | **不支持** | 0 | 消费级卡，无GPUDirect RDMA |
| RTX A6000 | 部分支持 | 2 | 专业卡但GDR支持有限 |

### 验证方法

```bash
# 1. 查看GID表（确认GID_INDEX）
show_gids

# 2. 开启DEBUG模式运行一次测试，确认参数生效
export NCCL_DEBUG=INFO
# 运行nccl-test，观察输出中的 "IB" "GDR" "Channel" 等关键字

# 3. 确认nvidia-peermem模块已加载（GDR前提）
lsmod | grep nvidia_peermem
# 如果未加载：sudo modprobe nvidia_peermem
```
