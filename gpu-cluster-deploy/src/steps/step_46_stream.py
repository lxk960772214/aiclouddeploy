"""
步骤46: STREAM 内存带宽测试

测量每台机器 CPU 访问内存的带宽（Copy / Scale / Add / Triad 四项，以 Triad 为准），
用于验证内存子系统和排查数据加载慢的问题。做法与 aicloud-platform 的 tests/stream 一致：

  - 数组规模 1 亿个元素（每个数组约 763MB），远大于 CPU 三级缓存，结果不虚高
  - OpenMP 多线程 + 线程绑核运行；只有 1 个线程时自动重跑一次
  - 理论带宽 = 通道数 × MT/s × 8 字节；通道数和频率从 dmidecode 读取，读不到时可用配置指定
  - 结论：有验收值按验收值；否则按理论带宽利用率（≥85% 通过、60~85% 告警、<60% 失败）；
    理论带宽未知时只记录实测值。输出里没有 Triad 结果一律判失败

这是 CPU 测试，在全部节点上运行，与有没有 GPU 无关。
"""

import os
import re
from typing import Any, Dict, List, Optional

from src.steps.base import BaseStep, StepResult, StepStatus
from src.utils import bench_parsers as bench

_VERDICT_TEXT = {bench.PASS: "通过", bench.WARN: "告警", bench.FAIL: "失败", bench.UNKNOWN: "仅记录"}


class StreamMemoryTest(BaseStep):
    """STREAM 内存带宽测试"""

    step_id = "46"
    step_name = "STREAM内存带宽测试"
    step_description = "编译并运行 STREAM，测量 CPU 内存带宽，按验收值或理论带宽利用率判定"
    requires_sudo = True   # 读内存信息（dmidecode）需要 root；没有权限时理论带宽按未知处理，不影响测试
    supports_batch = True
    skip_if_configured = False   # 测试每次都执行
    timeout = 900

    def _cfg(self, name: str, default: Any = None) -> Any:
        """读 test_packages 里的测试参数，没配置就用默认值"""
        config = getattr(self.versions, "test_packages", None) if getattr(self, "versions", None) else None
        value = getattr(config, name, None)
        return default if value is None else value

    def _dir(self, attr: str, default: str) -> str:
        return str(self._cfg(attr, default))

    def is_configured(self, host: str) -> tuple:
        return False, "测试步骤每次都执行"

    # ------------------------------------------------------------------ 编译
    def _unzip_hint(self, result: Dict[str, Any]) -> str:
        stderr = result.get("stderr", "") or ""
        if "not found" in stderr and "unzip" in stderr:
            return "（节点上没有 unzip，先在节点上执行 apt-get install -y unzip）"
        return f"（{stderr.strip()[:200]}）" if stderr.strip() else ""

    def _build_stream(self, host: str) -> bool:
        """把源码包放到工具目录并编译；已编好且数组规模一致时直接复用"""
        toolkit_dir, log_dir = self._dir("toolkit_dir", "/opt/gpu-test/toolkit"), self._dir("log_dir", "/opt/gpu-test/logs")
        package = str(self._cfg("stream", "STREAM-master.zip"))
        if not os.path.isabs(package):
            package = os.path.join(self._dir("packages_dir", "packages"), package)
        array_size = int(self._cfg("stream_array_size", 100000000))
        src_dir = f"{toolkit_dir}/{os.path.splitext(os.path.basename(package))[0]}"

        self._ensure_remote_dirs(host, toolkit_dir, log_dir)

        state = self.execute_on_host(
            host, f"test -f {src_dir}/stream.c && echo source_ok; "
                  f"test -x {src_dir}/stream && cat {src_dir}/stream.array_size 2>/dev/null")
        self._assert_connected(host, state)
        output = state.get("stdout", "")
        if "source_ok" in output and output.strip().endswith(str(array_size)):
            self.logger.info(f"[{host}] STREAM 已编译（数组规模 {array_size}），直接复用")
            return True

        if "source_ok" not in output:
            if not os.path.exists(package):
                self.logger.error(f"[{host}] 找不到 STREAM 源码包: {package}")
                return False
            remote_zip = f"{toolkit_dir}/{os.path.basename(package)}"
            uploaded = self.put_file([host], package, remote_zip)
            if not uploaded.get(host):
                self.logger.error(f"[{host}] 上传 {os.path.basename(package)} 失败")
                return False
            unzipped = self.execute_on_host(host, f"cd {toolkit_dir} && unzip -q -o {remote_zip}")
            if not unzipped.get("success"):
                self.logger.error(f"[{host}] 解压 {remote_zip} 失败{self._unzip_hint(unzipped)}")
                return False

        compiler = self.execute_on_host(host, "command -v gcc || echo no_compiler")
        if "no_compiler" in compiler.get("stdout", ""):
            self.logger.error(f"[{host}] 节点上没有 gcc，无法编译 STREAM（step 01 会安装编译工具）")
            return False

        # 把数组规模写进源码：这一行只替换 STREAM_ARRAY_SIZE 后面的数字，重复执行不会叠加位
        self.execute_on_host(
            host, f"cd {src_dir} && sed -i '/define[[:space:]][[:space:]]*STREAM_ARRAY_SIZE/s/[0-9][0-9]*/{array_size}/' stream.c")
        self.logger.info(f"[{host}] 编译 STREAM（数组规模 {array_size}）...")
        build_log = f"{log_dir}/build_stream_{host.replace('.', '_')}.log"
        built = self.execute_on_host(
            host, f"cd {src_dir} && gcc -fopenmp -O3 -mcmodel=large -DSTREAM_ARRAY_SIZE={array_size} "
                  f"-o stream stream.c -lm > {build_log} 2>&1", timeout=600)
        if not built.get("success"):
            self.logger.error(f"[{host}] STREAM 编译失败，日志: {build_log}")
            return False
        self.execute_on_host(host, f"echo {array_size} > {src_dir}/stream.array_size")
        self.logger.info(f"[{host}] STREAM 编译完成")
        return True

    # ------------------------------------------------------------------ 运行
    def _physical_cores(self, host: str) -> Optional[int]:
        """物理核数（每颗 CPU 的核数 × CPU 颗数），用作线程数：一个线程占一个物理核"""
        lscpu = self.execute_on_host(host, "lscpu", log_output=False)
        cores = re.search(r"Core\(s\) per socket:\s*(\d+)", lscpu.get("stdout", ""))
        sockets = re.search(r"Socket\(s\):\s*(\d+)", lscpu.get("stdout", ""))
        return int(cores.group(1)) * int(sockets.group(1)) if cores and sockets else None

    def _run_stream(self, host: str, src_dir: str, log_file: str, env_prefix: str = "") -> Optional[str]:
        """运行一次 STREAM，返回完整输出；程序没有正常结束返回 None"""
        ran = self.execute_on_host(host, f"cd {src_dir} && {env_prefix}./stream > {log_file} 2>&1", timeout=600)
        if not ran.get("success"):
            self.logger.warning(f"[{host}] STREAM 运行失败（退出码 {ran.get('exit_code')}）")
            return None
        return self._read_remote_file(host, log_file) or None

    def _memory_inventory(self, host: str) -> str:
        """读取内存条信息。需要 root：以 root 运行时直接读，否则试免密 sudo"""
        inventory = self.execute_on_host(
            host, 'if [ "$(id -u)" = "0" ]; then dmidecode -t memory; else sudo -n dmidecode -t memory; fi',
            sudo=True, log_output=False)
        return inventory.get("stdout", "") if inventory.get("success") else ""

    def _run_test_on_host(self, host: str) -> Dict[str, Any]:
        src_dir = f"{self._dir('toolkit_dir', '/opt/gpu-test/toolkit')}/" \
                  f"{os.path.splitext(os.path.basename(str(self._cfg('stream', 'STREAM-master.zip'))))[0]}"
        result_dir = self._dir("result_dir", "/opt/gpu-test/result")
        self._ensure_remote_dirs(host, result_dir)
        shown_hostname = self.execute_on_host(host, "hostname")
        hostname = shown_hostname.get("stdout", host).strip() or host
        log_file = f"{result_dir}/stream_{hostname}.log"

        # 第一次：一个线程占一个物理核，并绑定到核上（不绑定时线程会漂移，实测偏低约 7%）
        cores = self._physical_cores(host)
        bind_env = f"OMP_NUM_THREADS={cores} OMP_PROC_BIND=close OMP_PLACES=cores " if cores else ""
        output = self._run_stream(host, src_dir, log_file, bind_env) or ""
        parsed = bench.parse_stream_log(output)
        if parsed.get("triad_gbs") is None:
            # 绑核方式在个别环境里会失败（老版线程库、容器限制），退回默认方式重跑
            output = self._run_stream(host, src_dir, log_file) or ""
            parsed = bench.parse_stream_log(output)
        if parsed.get("threads") == 1:
            self.logger.info(f"[{host}] 只用到 1 个线程，设置线程亲和后重跑一次")
            rerun = self._run_stream(host, src_dir, log_file, "KMP_AFFINITY=compact OMP_NUM_THREADS=$(nproc) ") or ""
            reparsed = bench.parse_stream_log(rerun)
            if reparsed.get("threads", 1) and reparsed.get("threads") > 1 and reparsed.get("triad_gbs") is not None:
                output, parsed = rerun, reparsed

        verdict, note = bench.stream_verdict(parsed.get("triad_gbs"))
        if verdict == bench.FAIL:
            self.logger.error(f"[{host}] STREAM {note}")
            return {"success": False, "verdict": verdict, "note": note}

        probe = bench.parse_dmidecode_memory(self._memory_inventory(host))
        theory = bench.stream_theory(probe, channels=self._cfg("stream_channels"), mtps=self._cfg("stream_mtps"))
        if not theory["theory_gbs"]:
            self.logger.info(f"[{host}] 读不到内存通道信息或频率，无法计算理论带宽；"
                             "可在 versions.yaml 的 test_packages 里配置 stream_channels / stream_mtps")
        verdict, note = bench.stream_verdict(
            parsed["triad_gbs"], theory["theory_gbs"], self._cfg("stream_triad_gbs_min"), parsed.get("threads"))

        rates = parsed["rates_gbs"]

        def gbs(name: str) -> str:
            return f"{rates.get(name, 0):.1f}"

        self.logger.info(f"[{host}] STREAM: Copy {gbs('copy')} | Scale {gbs('scale')} | Add {gbs('add')} | "
                         f"Triad {gbs('triad')} GB/s；线程数 {parsed.get('threads')}；"
                         f"每个数组 {parsed.get('memory_per_array')}")
        if theory["theory_gbs"]:
            self.logger.info(f"[{host}] 理论带宽 {theory['theory_gbs']} GB/s"
                             f"（{theory['note']}，运行频率 {theory['mtps']} MT/s）")
        log = self.logger.error if verdict == bench.FAIL else (self.logger.warning if verdict == bench.WARN else self.logger.info)
        log(f"[{host}] STREAM 结论: {_VERDICT_TEXT[verdict]} — {note}")

        summary = "\n".join(filter(None, [
            f"STREAM Rates GB/s: Copy={gbs('copy')} Scale={gbs('scale')} Add={gbs('add')} Triad={gbs('triad')}",
            f"STREAM Threads: {parsed.get('threads')}",
            f"STREAM Theory GB/s: {theory['theory_gbs']}" if theory["theory_gbs"] else "STREAM Theory GB/s: unknown",
            f"STREAM Theory Note: {theory['note']}",
            f"STREAM Verdict: {verdict} - {note}",
        ]))
        summary_file = f"{result_dir}/stream_summary_{hostname}.log"
        self.execute_on_host(host, f"cat > {summary_file} << 'EOF'\n{summary}\nEOF")

        return {"success": verdict != bench.FAIL, "verdict": verdict, "note": note,
                "rates_gbs": rates, "triad_gbs": parsed["triad_gbs"], "threads": parsed.get("threads"),
                "theory": theory, "log_file": log_file}

    # ------------------------------------------------------------------ 入口
    def execute(self, hosts: List[str]) -> StepResult:
        build_hosts = self._get_compile_hosts(hosts)
        self.logger.info(f"编译策略: {self._get_compile_strategy()}，编译节点: {build_hosts}")
        for host in build_hosts:
            if not self._build_stream(host):
                return StepResult(step_id=self.step_id, step_name=self.step_name,
                                  status=StepStatus.FAILED, message="STREAM 编译失败")

        self.logger.info("开始在全部节点上运行 STREAM 内存带宽测试...")
        results = self._run_on_hosts_parallel(hosts, self._run_test_on_host)
        for host, result in sorted(results.items()):
            if "verdict" not in result:   # 运行过程中抛了异常
                self.logger.error(f"[{host}] STREAM 测试异常: {result.get('error')}")

        passed = [host for host, result in results.items() if result.get("success")]
        detail = "；".join(f"{host}: {_VERDICT_TEXT.get(result.get('verdict'), '失败')}"
                          + (f"（Triad {result['triad_gbs']:.1f} GB/s）" if result.get("triad_gbs") else "")
                          for host, result in sorted(results.items()))
        return StepResult(
            step_id=self.step_id, step_name=self.step_name,
            status=StepStatus.SUCCESS if len(passed) == len(results) else StepStatus.FAILED,
            message=f"STREAM 内存带宽测试完成，通过 {len(passed)}/{len(results)} 台 — {detail}",
            host_results=results)

    def post_check(self, hosts: List[str]) -> bool:
        result_dir = self._dir("result_dir", "/opt/gpu-test/result")
        for host in hosts:
            result = self.execute_on_host(host, f"ls {result_dir}/stream_summary_*.log >/dev/null 2>&1")
            if not result.get("success"):
                return False
        return True
