"""
步骤40: CUBLAS Matmul 基准测试

测试每张GPU的CUBLAS矩阵乘法性能。

cublasMatmulBench 是预编译程序，按 CUDA 主版本各有一个（packages 下的 cublasMatmulBench_cu12、
cublasMatmulBench_cu13）。每台节点按它自己的 CUDA 版本选用，两个程序缺一个时用另一个兜底：
CUDA 12 版的程序在只装了 CUDA 13 的节点上缺 libcublasLt.so.12，这时用本地包里的 CUDA 12 运行库补上。
"""

import os
import re
from typing import Any, Dict, List, Optional, Tuple
from pathlib import Path
from src.report import theory
from src.steps.base import BaseStep, StepResult, StepStatus
from src.utils import bench_parsers as bench


class CUBLASBenchmark(BaseStep):
    """CUBLAS Matmul基准测试"""

    step_id = "40"
    step_name = "CUBLAS基准测试"
    step_description = "测试每张GPU的CUBLAS矩阵乘法性能"
    requires_sudo = False
    supports_batch = True
    timeout = 3600  # 每张卡 8 种精度，多数精度各迭代 200 次
    skip_if_configured = False  # 测试步骤: 始终运行, 不因测试工具已存在而跳过

    # 显示名 → 程序里的精度代码（与 bench_parsers 读汇总文件用的同一份）；矩阵规模不分机型统一为 15360×18176×8192
    CUBLAS_MODES = bench.CUBLAS_MODE_NAMES
    # 迭代次数单独配置的精度（其余精度用 cublas_t）
    CUBLAS_MODES_ITERATIONS = {"ddd": "cublas_t_ddd", "sss": "cublas_t_sss"}
    CARD_DEVIATION_PCT = 5  # 比最快的卡低超过这个百分比，提示为慢卡
    # 每个主版本一个预编译程序：(配置项, packages 下的文件名)。节点上保存为 cublasMatmulBench_cu<主版本>
    TOOL_BUILDS = {"13": ("cublas_bench_cuda13", "cublasMatmulBench_cu13"),
                   "12": ("cublas_bench", "cublasMatmulBench_cu12")}
    DEFAULT_WARMUP = 20     # 支持 -W 的程序每个精度正式计时前先预热这么多次（程序自带的默认值是 100）

    def _get_log_dir(self) -> str:
        """每种精度每张卡的完整输出放在这里"""
        config = self._get_test_config()
        return config.log_dir if config else "/opt/gpu-test/logs"

    def _get_cuda_home(self, host: str) -> str:
        """获取CUDA安装路径，优先使用/usr/local/cuda符号链接，若无效则查找cuda-版本目录"""
        # 检查/usr/local/cuda是否是有效路径（非悬空符号链接）
        check_cmd = "test -d /usr/local/cuda/include && echo 'valid' || echo 'invalid'"
        result = self.execute_on_host(host, check_cmd)
        if result.get("stdout", "").strip() == "valid":
            return "/usr/local/cuda"
        # 查找/usr/local/cuda-*目录，取最新版本
        find_cmd = "ls -d /usr/local/cuda-* 2>/dev/null | sort -V | tail -1"
        find_result = self.execute_on_host(host, find_cmd)
        cuda_path = find_result.get("stdout", "").strip()
        if cuda_path:
            self.logger.info(f"[{host}] /usr/local/cuda 无效，使用 {cuda_path}")
            return cuda_path
        # 回退到默认路径
        self.logger.warning(f"[{host}] 未找到有效的CUDA安装路径，使用默认 /usr/local/cuda")
        return "/usr/local/cuda"

    def _get_test_config(self):
        """获取测试配置"""
        if hasattr(self, 'versions') and self.versions and hasattr(self.versions, 'test_packages'):
            return self.versions.test_packages
        return None

    def _get_toolkit_dir(self) -> str:
        """获取工具包目录路径"""
        config = self._get_test_config()
        if config:
            return config.toolkit_dir
        return "/opt/gpu-test/toolkit"

    def _get_result_dir(self) -> str:
        """获取测试结果目录"""
        config = self._get_test_config()
        if config:
            return config.result_dir
        return "/opt/gpu-test/result"

    def is_configured(self, host: str) -> tuple:
        """检查测试工具是否存在"""
        toolkit_dir = self._get_toolkit_dir()
        check_cmd = (f"test -x {toolkit_dir}/cublasMatmulBench_cu13 -o -x {toolkit_dir}/cublasMatmulBench_cu12"
                     " && echo 'exists' || echo 'not_exists'")
        result = self.execute_on_host(host, check_cmd)
        if result.get("stdout", "").strip() == "exists":
            return True, "CUBLAS测试工具已存在"
        return False, "CUBLAS测试工具不存在"

    def _get_package_path(self, config_key: str, default_filename: str) -> Optional[str]:
        """获取工具包的本地绝对路径"""
        config = self._get_test_config()
        if config:
            pkg_value = getattr(config, config_key, None)
            if pkg_value:
                return pkg_value
        return os.path.join(os.getcwd(), "packages", default_filename)

    def _local_tool(self, major: str) -> Optional[str]:
        """控制机上 CUDA <major> 版本的程序文件；没有返回 None"""
        config = self._get_test_config()
        config_key, default_name = self.TOOL_BUILDS[major]
        path = self._get_package_path(config_key, default_name)
        if os.path.exists(path):
            return path
        if config and getattr(config, config_key, None):
            return None             # 配置里指定了路径但文件不存在：不去猜别的文件
        # 兼容以前的目录：CUDA 12 版本的程序以前就叫 cublasMatmulBench
        legacy = os.path.join(os.path.dirname(path), "cublasMatmulBench")
        if major == "12" and os.path.exists(legacy):
            return legacy
        return None

    def _remote_tool(self, major: str) -> str:
        return f"{self._get_toolkit_dir()}/cublasMatmulBench_cu{major}"

    def _library_path(self, host: str) -> str:
        """运行程序时的库路径：CUDA 12 兼容库目录 + 本机 CUDA 的 lib64"""
        return (f"LD_LIBRARY_PATH={self._compat_dir()}:{self._get_cuda_home(host)}/lib64:$LD_LIBRARY_PATH")

    def _node_cuda_majors(self, host: str) -> List[str]:
        """节点上装了哪些主版本的 cuBLAS 库（也就是能直接运行哪个版本的 CUDA 程序）"""
        cuda_home = self._get_cuda_home(host)
        command = (f"ls {cuda_home}/lib64/libcublasLt.so.[0-9]* 2>/dev/null | sed 's/.*\\.so\\.//' | cut -d. -f1 | sort -u")
        result = self.execute_on_host(host, command, log_output=False)
        self._assert_connected(host, result)
        majors = [line.strip() for line in result.get("stdout", "").splitlines() if line.strip().isdigit()]
        if majors:
            return majors
        found = re.search(r"cuda-(\d+)", cuda_home)
        return [found.group(1)] if found else []

    def _build_order(self, majors: List[str]) -> List[str]:
        """先试节点上有对应 CUDA 库的版本，再试另一个（另一个需要补运行库或本来就用不了）"""
        matched = [major for major in ("13", "12") if major in majors]
        return matched + [major for major in ("13", "12") if major not in matched]

    def _upload_tool(self, host: str, local: str, remote: str) -> bool:
        """保证节点上有这个程序（大小与本地文件一致），成功返回 True"""
        shown = self.execute_on_host(host, f"test -x {remote} && stat -c %s {remote}", log_output=False)
        self._assert_connected(host, shown)
        if shown.get("stdout", "").strip() == str(os.path.getsize(local)):
            return True
        self.logger.info(f"[{host}] 上传 CUBLAS 测试程序 {os.path.basename(local)}")
        self._ensure_remote_dirs(host, os.path.dirname(remote))
        if not self.put_file([host], local, remote).get(host) or not self.execute_on_host(host, f"chmod +x {remote}").get("success"):
            self.logger.error(f"[{host}] 上传 {os.path.basename(local)} 失败")
            return False
        return True

    def _prepare_tool(self, host: str) -> Tuple[Optional[str], Optional[str]]:
        """为这台节点选一个能运行的测试程序。返回 (节点上的程序路径, 不能用的原因)"""
        problems: List[str] = []
        for major in self._build_order(self._node_cuda_majors(host)):
            local = self._local_tool(major)
            if not local:
                problems.append(f"控制机上没有 CUDA {major} 版本的程序（{self.TOOL_BUILDS[major][1]}）")
                continue
            remote = self._remote_tool(major)
            if not self._upload_tool(host, local, remote):
                problems.append(f"{os.path.basename(local)} 上传失败")
                continue
            problem = self._ensure_tool_loadable(host, remote)
            if not problem:
                self.logger.info(f"[{host}] 使用 {os.path.basename(local)}")
                return remote, None
            problems.append(f"{os.path.basename(local)}：{problem}")
        return None, "；".join(problems)

    def _warmup_flag(self, host: str, tool: Optional[str]) -> str:
        """程序支持 -W（预热次数）时加上它；老版本的程序没有这个参数"""
        if not tool:
            return ""
        cache = getattr(self, "_warmup_flags", None)
        if cache is None:
            cache = self._warmup_flags = {}
        if tool not in cache:
            # 用法说明里列出了 -W= 就是支持；只是打印用法，不占用 GPU
            shown = self.execute_on_host(host, f"{self._library_path(host)} {tool} -h 2>&1 | grep -c '^-W='",
                                         log_output=False)
            self._assert_connected(host, shown)
            cache[tool] = shown.get("stdout", "").strip() not in ("", "0")
        if not cache[tool]:
            return ""
        config = self._get_test_config()
        return " -W=%d" % int(getattr(config, "cublas_warmup", None) or self.DEFAULT_WARMUP)

    def _run_test_on_host(self, host: str) -> Dict[str, Any]:
        """在单个节点运行CUBLAS测试"""
        result_dir = self._get_result_dir()

        self.logger.info(f"[{host}] 开始CUBLAS基准测试...")

        self._tools = getattr(self, "_tools", None) or {}
        tool = self._tools.get(host)
        if not tool:
            tool, problem = self._prepare_tool(host)
            if not tool:
                return {"success": False, "error": problem}
            self._tools[host] = tool

        # 获取GPU数量
        gpu_count_cmd = "nvidia-smi --query-gpu=count --format=csv,noheader | head -1"
        gpu_result = self.execute_on_host(host, gpu_count_cmd)
        if not gpu_result.get("success"):
            return {"success": False, "error": "获取GPU数量失败"}

        gpu_count = int(gpu_result.get("stdout", "0").strip())
        self.logger.info(f"[{host}] GPU数量: {gpu_count}")

        # 创建结果目录
        self._ensure_remote_dirs(host, result_dir)

        # 运行测试。每卡的原始日志和最后的汇总文件都带着本机的主机名：log_dir 是多台节点共用的，各节点并行测试，
        # 不带主机名的文件会写进同一个文件，跑完后从里面读回的可能是另一台节点的算力
        shown = self.execute_on_host(host, "hostname")
        hostname = (shown.get("stdout") or "").strip() or host
        log_dir = self._get_log_dir()
        self._ensure_remote_dirs(host, result_dir, log_dir)
        modes = self._modes_for(host)
        if len(modes) < len(self.CUBLAS_MODES):
            skipped = "、".join(name for name, _ in self.CUBLAS_MODES if (name, _) not in modes)
            self.logger.info(f"[{host}] 这型 GPU 不支持 {skipped}，不测试")
        test_results = []
        for gpu_id in range(gpu_count):
            self.logger.info(f"[{host}] 测试 GPU {gpu_id}...")

            env_cmd = (f"export CUDA_VISIBLE_DEVICES={gpu_id} && export PATH={self._get_cuda_home(host)}/bin:$PATH"
                       f" && export {self._library_path(host)}")

            gpu_perf = {"gpu_id": gpu_id}
            for name, mode in modes:
                gpu_perf[name] = self._run_mode(host, env_cmd, mode, gpu_id, log_dir, hostname, tool)
                if gpu_perf[name] is None:
                    self.logger.error(f"[{host}] GPU {gpu_id} 的 {name}（{mode}）没有得到算力结果")
            test_results.append(gpu_perf)

        # 各精度下卡间对比：明显慢于最快那张的卡单独提示
        for name, mode in modes:
            values = {item["gpu_id"]: item[name] for item in test_results if item.get(name) is not None}
            slow = bench.outlier_cards(values, self.CARD_DEVIATION_PCT)
            mean = sum(values.values()) / len(values) if values else None
            if mean:
                self.logger.info(f"[{host}] {name} 平均 {mean:.1f} GFLOPS（{len(values)} 张卡有结果）")
            for card, value in slow.items():
                self.logger.warning(f"[{host}] {name}: GPU {card} 为 {value:.1f} GFLOPS，"
                                    f"比最快的卡低超过 {self.CARD_DEVIATION_PCT:g}%，建议单独复测这张卡")

        # 保存结果
        names = [name for name, _ in modes]
        result_lines = []
        for r in test_results:
            line = "GPU {} | ".format(r["gpu_id"]) + " | ".join(
                "{}: {}".format(name, "{:.1f}".format(r[name]) if r.get(name) is not None else "N/A") for name in names)
            result_lines.append(line)
            self.logger.info(f"[{host}] {line}")

        result_file = f"{result_dir}/cublas_{hostname}.log"
        write_cmd = f"cat > {result_file} << 'EOF'\n" + "\n".join(result_lines) + "\nEOF"
        self.execute_on_host(host, write_cmd)

        # 每张卡、每种精度都必须有算力数值；缺任何一项都不算测试通过
        measurements = sum(len([name for name in names if item.get(name) is not None]) for item in test_results)
        expected = len(test_results) * len(names)
        return {"success": measurements == expected, "gpu_count": gpu_count, "results": test_results,
                "error": None if measurements == expected else f"{expected - measurements} 项没有算力结果"}

    def _gpu_profile(self, host: str) -> Optional[Dict[str, Any]]:
        """这台节点的显卡在规格表里的条目（决定支持哪些精度）；没收录的型号返回 None"""
        if not hasattr(self, "_profiles"):
            self._profiles: Dict[str, Optional[Dict[str, Any]]] = {}
        if host not in self._profiles:
            name = self.execute_on_host(host, "nvidia-smi --query-gpu=name --format=csv,noheader | head -1")
            self._assert_connected(host, name)
            self._profiles[host] = theory.match_profile(name.get("stdout", "").strip())
        return self._profiles[host]

    def _modes_for(self, host: str) -> List[Tuple[str, str]]:
        """这台节点的 GPU 支持的精度。A100 / A800 等 Ampere 显卡没有 FP8 Tensor Core，不测 FP8
        （原来照样测，结果每张卡都缺一项，整步判失败）"""
        profile = self._gpu_profile(host)
        if profile:
            return [(name, mode) for name, mode in self.CUBLAS_MODES if mode in profile["cublas_modes"]]
        return list(self.CUBLAS_MODES)

    def _compat_dir(self) -> str:
        return f"{self._get_toolkit_dir()}/cuda12_compat"

    def _missing_libs(self, host: str, tool: str) -> List[str]:
        """程序加载时还缺哪些库（空列表表示都能找到）。库路径与正式运行时用的一致"""
        command = (f"test -x {tool} && {self._library_path(host)} ldd {tool} 2>&1"
                   " | awk '/not found/{print $1}' | sort -u")
        result = self.execute_on_host(host, command, log_output=False)
        self._assert_connected(host, result)
        return result.get("stdout", "").split()

    def _ensure_tool_loadable(self, host: str, tool: str) -> Optional[str]:
        """确认这个程序能在节点上加载；做不到时返回原因

        优先用的是和节点的 CUDA 版本一致的程序。走到"补运行库"这一步，说明节点上只有另一个主版本的 CUDA：
        典型情况是 CUDA 13 的节点上运行 CUDA 12 版的程序，缺 libcublasLt.so.12（2026-12-23，A100 + CUDA 13.0）。
        做法同 aicloud-platform：先在节点上找这些库，找不到就用本地的 CUDA 12 运行库包
        （packages/cuda12_compat-libs.tar.gz）补到 toolkit_dir/cuda12_compat，运行时把它加到
        LD_LIBRARY_PATH 的最前面。新驱动可以直接运行 CUDA 12 的程序。
        """
        name = os.path.basename(tool)
        compat = self._compat_dir()
        missing = self._missing_libs(host, tool)
        if not missing:
            return None

        # ① 节点上已有的同名库（其它目录里装过的 CUDA 12），用软链接收进来
        self._ensure_remote_dirs(host, compat)
        for lib in missing:
            search = (f"ldconfig -p 2>/dev/null | awk -v l={lib} '$1 == l {{print $NF}}' | head -1; "
                      f"find /usr/local/cuda* /usr/lib /usr/lib64 /usr/local/lib /opt -name {lib} 2>/dev/null | sort -V | tail -1")
            found = self.execute_on_host(host, search, log_output=False)
            self._assert_connected(host, found)
            path = next((line.strip() for line in found.get("stdout", "").splitlines() if line.strip()), "")
            if path:
                self.logger.info(f"[{host}] 用节点上已有的 {path} 提供 {lib}")
                self.execute_on_host(host, f"ln -sf '{path}' {compat}/{lib}")
        missing = self._missing_libs(host, tool)
        if not missing:
            return None

        # ② 本地的 CUDA 12 运行库包只提供 .so.12 的库；缺的不是这类库时帮不上忙
        if not all(lib.endswith(".so.12") for lib in missing):
            return f"{name} 需要 {'、'.join(missing)}，节点上没有找到"
        package = self._get_package_path("cublas_cuda12_compat", "cuda12_compat-libs.tar.gz")
        if not os.path.exists(package):
            return (f"{name} 需要 {'、'.join(missing)}，节点上没有找到。"
                    f"请把 CUDA 12 运行库包放到 {package}（或在 versions.yaml 里用 test_packages.cublas_cuda12_compat 指定路径）")
        self.logger.info(f"[{host}] 节点上缺少 {'、'.join(missing)}，上传 CUDA 12 运行库包并解压到 {compat}")
        self._ensure_remote_dirs(host, compat)
        remote_package = f"{compat}/cuda12_compat-libs.tar.gz"
        if not self.put_file([host], package, remote_package).get(host):
            return f"CUDA 12 运行库包上传失败: {package}"
        unpacked = self.execute_on_host(host, f"tar -xzf {remote_package} -C {compat} && rm -f {remote_package}", timeout=600)
        if not unpacked.get("success"):
            return f"CUDA 12 运行库包解压失败: {(unpacked.get('stderr') or '')[:200]}"

        missing = self._missing_libs(host, tool)
        if missing:
            return f"补齐运行库之后 {name} 仍然缺少 {'、'.join(missing)}"
        self.logger.info(f"[{host}] 已补齐 CUDA 12 运行库，{name} 可以加载")
        return None

    def _iterations(self, config_key: Optional[str]) -> int:
        """某种精度的迭代次数：FP64 / FP32 单次很慢，用各自的配置值，其余用统一值"""
        config = self._get_test_config()
        base = getattr(config, "cublas_t", 200) if config else 200
        return int(getattr(config, config_key, None) or base) if config and config_key else int(base)

    def _run_mode(self, host: str, env_cmd: str, mode: str, gpu_id: int, log_dir: str, hostname: str,
                  tool: Optional[str] = None) -> Optional[float]:
        """跑一种精度，返回算力（GFLOPS）。原始输出写到 log_dir 下的 cublas_<精度>_gpu<N>[_retry]_<主机名>.log

        第一次按程序默认方式运行；没有任何结果时带 -p=0 再跑一次
        （预编译的程序里没有这种架构的代码时，报 no kernel image，-p=0 可以绕过）。
        结果从完整输出里取，不再依赖输出在第几列。
        """
        result = None
        warmup = self._warmup_flag(host, tool)
        for suffix, flag in (("", ""), ("_retry", " -p=0")):
            log_file = f"{log_dir}/cublas_{mode}_gpu{gpu_id}{suffix}_{hostname}.log"
            test_cmd = (f"{env_cmd} && {tool} -P={mode} -m=15360 -n=18176 -k=8192 "
                        f"-T={self._iterations(self.CUBLAS_MODES_ITERATIONS.get(mode))} -ta=1 -B=0{warmup}{flag} "
                        f"> {log_file} 2>&1; grep 'Gflops = ' {log_file} | tail -1")
            perf_result = self.execute_on_host(host, test_cmd, timeout=900)
            self._assert_connected(host, perf_result)
            result = bench.parse_cublas_gflops(perf_result.get("stdout", ""))
            if result is not None:
                if suffix:
                    self.logger.info(f"[{host}] GPU {gpu_id} {mode}: 默认方式无结果，带 -p=0 重试成功")
                return result
            tail = self._log_tail(host, log_file)
            self.logger.warning(f"[{host}] GPU {gpu_id} {mode} 没有算力结果，输出末尾: {tail}")
            if "error while loading shared libraries" in tail or "CUDA driver version" in tail:
                # 程序自身没能运行起来（缺库、驱动不匹配），换参数重试不会有用
                return None
        return None

    def _log_tail(self, host: str, log_file: str, lines: int = 3) -> str:
        """日志的最后几行，报错时带出来便于判断原因"""
        tail = self.execute_on_host(host, f"tail -{lines} {log_file} 2>/dev/null")
        return " / ".join(line.strip() for line in tail.get("stdout", "").splitlines() if line.strip())[:400]

    def execute(self, hosts: List[str]) -> StepResult:
        """执行CUBLAS基准测试"""
        # 筛选有GPU的节点
        gpu_hosts = self._get_gpu_hosts(hosts)
        if not gpu_hosts:
            return StepResult(
                step_id=self.step_id,
                step_name=self.step_name,
                status=StepStatus.SKIPPED,
                message="没有GPU节点，跳过测试"
            )

        # 每台节点选用与它的 CUDA 版本匹配的程序，并确认能加载。串行执行：共享的工具目录里同一个文件不并发上传。
        # 缺库时对每张卡、每种精度重试都没有用，在这里一次说清原因
        self._tools: Dict[str, str] = {}
        unusable = {}
        for host in gpu_hosts:
            tool, problem = self._prepare_tool(host)
            if tool:
                self._tools[host] = tool
            else:
                unusable[host] = problem or "没有可用的测试程序"
                self.logger.error(f"[{host}] {unusable[host]}")
        if len(unusable) == len(gpu_hosts):
            return StepResult(
                step_id=self.step_id,
                step_name=self.step_name,
                status=StepStatus.FAILED,
                message="没有可用的 cublasMatmulBench: " + "; ".join(f"[{host}] {reason}" for host, reason in unusable.items()),
                errors=[f"[{host}] {reason}" for host, reason in unusable.items()]
            )

        # 所有GPU节点并行运行测试
        self.logger.info("工具就绪，开始并行运行CUBLAS测试...")
        usable = [host for host in gpu_hosts if host in self._tools]
        results = self._run_on_hosts_parallel(usable, self._run_test_on_host)
        for host, reason in unusable.items():
            results[host] = {"success": False, "error": reason}

        success_count = sum(1 for r in results.values() if r.get("success"))

        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS if success_count == len(results) else StepStatus.FAILED,
            message=f"CUBLAS测试完成，成功: {success_count}/{len(results)}",
            host_results=results
        )

    def post_check(self, hosts: List[str]) -> bool:
        """验证测试结果"""
        result_dir = self._get_result_dir()
        for host in hosts:
            check_cmd = f"ls {result_dir}/cublas_*.log >/dev/null 2>&1"
            result = self.execute_on_host(host, check_cmd)
            if not result.get("success"):
                return False
        return True
