#!/usr/bin/env bash
# 在节点上采集性能测试报告（步骤 47）需要的硬件信息，并打包。
#
# 用法（建议以 root 运行：读内存条信息需要 root）：
#     bash scripts/collect_hardware_information.sh [输出目录]
# 产物：
#     <输出目录>/hardware/*.txt          每条只读命令的输出；文件名对应 src/report/hardware.py 里的采集项
#     <输出目录>/hardware_<主机名>.tgz    上面这个目录的压缩包
#
# 之后把压缩包拷到放有测试结果文件（*.log）的目录里解压，再运行
#     python src/report/render.py <那个目录> -o report
# 就能生成报告。
#
# 只执行查询命令，除了输出目录，不在节点上写任何东西。

set -u          # 引用了没有赋值的变量就立即退出，不带着空变量继续往下写文件

OUT="${1:-.}"
if ! mkdir -p "$OUT"; then
    echo "无法创建输出目录: $OUT" >&2
    exit 1
fi
OUT="$(cd "$OUT" && pwd)" || exit 1
DIR="$OUT/hardware"
mkdir -p "$DIR" || exit 1

if [ "$(id -u)" != "0" ]; then
    echo "提示：当前不是 root。读不到内存条和机型信息时，请用 root 重新运行。" >&2
fi

# save <名称> <命令...>：把命令的标准输出和错误输出一起存到 <名称>.txt
# 命令失败时不中断，只在文件末尾记下退出码（之后能看出是缺命令还是没权限）
save() {
    local name="$1"
    shift
    local file="$DIR/$name.txt"
    "$@" > "$file" 2>&1
    local code=$?
    if [ "$code" -ne 0 ]; then
        echo "##### EXIT CODE: $code" >> "$file"
    fi
}

# 需要 root 的命令：不是 root 时用 sudo -n（不会停下来要密码）
as_root() {
    if [ "$(id -u)" = "0" ]; then
        "$@"
    else
        sudo -n "$@"
    fi
}

cuda_version() {
    local nvcc=""
    if [ -x /usr/local/cuda/bin/nvcc ]; then
        nvcc=/usr/local/cuda/bin/nvcc
    else
        nvcc="$(command -v nvcc)"
    fi
    [ -n "$nvcc" ] && "$nvcc" --version | grep release | awk '{print $5,$6}'
}

# 节点上各套 CUDA 自带的 cuBLAS 库版本（cublasMatmulBench 依赖其中某一个）
cublas_libraries() {
    ls /usr/local/cuda*/lib64/libcublasLt.so.* \
       /usr/local/cuda*/compat/lib.real/libcublasLt.so.* 2>/dev/null | head -20
}

rdma_devices() {
    ibstat 2>&1 || ibv_devinfo 2>&1
}

GPU_FIELDS="index,name,driver_version,compute_cap,memory.total,"
GPU_FIELDS="${GPU_FIELDS}power.limit,clocks.max.sm,"
GPU_FIELDS="${GPU_FIELDS}pcie.link.gen.max,pcie.link.width.max"

save os_release     cat /etc/os-release
save kernel         uname -r
save lscpu          lscpu
save memory         free -b
save memory_dimms   as_root dmidecode -t memory
save system_model   as_root dmidecode -t system
save gpu_list       nvidia-smi -L
save gpu_query      nvidia-smi "--query-gpu=$GPU_FIELDS" --format=csv,noheader
save gpu_topo       nvidia-smi topo -m
save nvlink_status  nvidia-smi nvlink -s
save nvlink_caps    nvidia-smi nvlink -c -i 0
save nvcc           cuda_version
save cuda_libs      cublas_libraries
save rdma           rdma_devices

echo "采集完成: $DIR"
for file in "$DIR"/*.txt; do
    name="$(basename "$file" .txt)"
    if grep -q '^##### EXIT CODE' "$file"; then
        echo "  [有报错] $name.txt   $(tail -1 "$file")"
    elif [ ! -s "$file" ]; then
        echo "  [空]     $name.txt"
    else
        echo "  [正常]   $name.txt   $(wc -c < "$file" | tr -d ' ') 字节"
    fi
done
if grep -q '^##### EXIT CODE' "$DIR/memory_dimms.txt" 2>/dev/null || [ ! -s "$DIR/memory_dimms.txt" ]; then
    echo "提示: memory_dimms.txt 里没有内存条信息（需要 root；个别机型或虚拟化环境下 BIOS 不提供）。" \
         "报告里的内存理论带宽会按 CPU 型号估算。"
fi

ARCHIVE="$OUT/hardware_$(hostname).tgz"
tar czf "$ARCHIVE" -C "$OUT" hardware
if [ ! -s "$ARCHIVE" ]; then
    echo "打包失败，没有生成 $ARCHIVE" >&2
    exit 1
fi
echo "已打包: $ARCHIVE"
echo "下一步: 把它拷到放有测试结果文件（*.log）的目录里解压（tar xzf），再运行" \
     "python src/report/render.py <那个目录> -o report"
