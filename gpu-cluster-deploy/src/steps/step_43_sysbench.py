"""
步骤43: Sysbench CPU性能测试

测试CPU性能，使用不同线程数进行测试
"""

import os
from typing import List, Dict, Any, Optional
from src.steps.base import BaseStep, StepResult, StepStatus
from src.utils import bench_parsers as bench


class SysbenchCPUTest(BaseStep):
    """Sysbench CPU性能测试"""

    step_id = "43"
    step_name = "Sysbench CPU测试"
    step_description = "测试CPU性能，使用不同线程数进行测试"
    requires_sudo = False
    supports_batch = True
    timeout = 300
    skip_if_configured = False  # 测试步骤: 始终运行, 不因 sysbench 已安装而跳过

    def _get_result_dir(self) -> str:
        """获取测试结果目录"""
        if hasattr(self, 'versions') and self.versions and hasattr(self.versions, 'test_packages'):
            return self.versions.test_packages.result_dir
        return "/opt/gpu-test/result"

    def is_configured(self, host: str) -> tuple:
        """检查sysbench是否安装"""
        check_cmd = "which sysbench && echo 'installed' || echo 'not_installed'"
        result = self.execute_on_host(host, check_cmd)
        stdout = result.get("stdout", "").strip()
        if stdout == "installed" or "/usr/bin/sysbench" in stdout:
            return True, "sysbench已安装"
        return False, "sysbench未安装"

    def _get_cpu_cores(self, host: str) -> int:
        """获取CPU核心数"""
        cores_cmd = "nproc"
        result = self.execute_on_host(host, cores_cmd)
        self._assert_connected(host, result)
        if result.get("success"):
            return int(result.get("stdout", "1").strip())
        return 1

    def _install_sysbench(self, host: str) -> Optional[str]:
        """安装 sysbench；装不上时返回原因，装好了返回 None"""
        # 先看安装方案。方案里如果有要卸载的软件，说明有依赖冲突（常见于与网络驱动自带的软件包冲突），
        # 真装下去会把别的软件卸掉，这种情况直接拒绝
        plan = self.execute_on_host(host, "apt-get -s install sysbench 2>&1")
        removing = self.removed_packages(plan.get("stdout", ""))
        if removing:
            return ("安装 sysbench 需要卸载其他软件包，已拒绝安装: " + "; ".join(removing[:5])
                    + "（多为与网络驱动自带的依赖冲突，请人工检查 apt-get -s install sysbench 的输出）")

        self.logger.info(f"[{host}] 安装sysbench...")
        install_cmd = "apt update -qq && apt install -y sysbench"
        install_result = self.execute_on_host(host, install_cmd, sudo=True, timeout=600)
        if not install_result.get("success"):
            tail = " / ".join(line.strip() for line in (install_result.get("stderr", "") + "\n"
                                                        + install_result.get("stdout", "")).splitlines()
                              if "are you root" in line or "E:" in line)[:300]
            return "sysbench安装失败" + (f"（{tail}）" if tail else "")
        return None

    def _run_test_on_host(self, host: str) -> Dict[str, Any]:
        """在单个节点运行Sysbench CPU测试"""
        result_dir = self._get_result_dir()

        self.logger.info(f"[{host}] 开始Sysbench CPU测试...")

        # 1. 检查sysbench是否安装
        check_cmd = "which sysbench && echo 'installed' || echo 'not_installed'"
        check_result = self.execute_on_host(host, check_cmd)
        self._assert_connected(host, check_result)

        if check_result.get("stdout", "").strip() == "not_installed":
            error = self._install_sysbench(host)
            if error:
                self.logger.error(f"[{host}] {error}")
                return {"success": False, "error": error}

        # 2. 获取CPU核心数
        cpu_cores = self._get_cpu_cores(host)
        self.logger.info(f"[{host}] CPU核心数: {cpu_cores}")

        # 3. 创建结果目录
        self._ensure_remote_dirs(host, result_dir)

        # 4. 线程数从 1 起逐档加倍一直到满核（核数不是 2 的幂时最后补一档满核），每档跑固定秒数
        config = self.versions.test_packages if getattr(self, "versions", None) and getattr(self.versions, "test_packages", None) else None
        test_time = int(getattr(config, "sysbench_time", 30) or 30)
        hostname_result = self.execute_on_host(host, "hostname")
        hostname = hostname_result.get("stdout", host).strip()

        test_results = []
        events = {}
        for threads in bench.sysbench_thread_tiers(cpu_cores):
            self.logger.info(f"[{host}] 测试线程数: {threads}（{test_time} 秒）")

            test_cmd = (f"sysbench --threads={threads} --time={test_time} --report-interval=2 cpu run 2>/dev/null"
                        f" | grep -E 'events per second:|min:|avg:|max:|95th percentile:' | tr '\\n' ','")
            test_result = self.execute_on_host(host, test_cmd, timeout=test_time + 120)
            self._assert_connected(host, test_result)

            perf_data = test_result.get("stdout", "").strip().rstrip(",")
            rate = bench.sysbench_events_of(perf_data) if test_result.get("success") else None
            test_results.append({"threads": threads, "perf": perf_data or "N/A", "eps": rate})
            if rate:
                events[threads] = rate
                self.logger.info(f"[{host}] 线程数 {threads}: {rate:.2f} events/s")
            else:
                self.logger.error(f"[{host}] 线程数 {threads} 没有得到结果")

        summary = bench.sysbench_summary(events)
        if summary:
            self.logger.info(
                f"[{host}] sysbench 峰值 {summary['peak_eps']:.2f} events/s（{summary['peak_threads']} 线程）；"
                f"满核 {summary['full_core_threads']} 线程 {summary['full_core_eps']:.2f} events/s；"
                f"线程扩展比（峰值 ÷ 单线程）{summary.get('scaling')}")

        # 5. 保存结果
        result_lines = [f"线程数: {r['threads']} | {r['perf']}" for r in test_results]
        if summary:
            result_lines.insert(0, f"峰值 events/s: {summary['peak_eps']:.2f}（{summary['peak_threads']} 线程） | "
                                   f"满核 events/s: {summary['full_core_eps']:.2f} | 线程扩展比: {summary.get('scaling')}")
        result_file = f"{result_dir}/sysbench_{hostname}.log"
        write_cmd = f"cat > {result_file} << 'EOF'\n" + "\n".join(result_lines) + "\nEOF"
        self.execute_on_host(host, write_cmd)

        # 一个线程档位都没有结果不算测完
        return {"success": bool(events), "cpu_cores": cpu_cores, "results": test_results, "summary": summary,
                "error": None if events else "没有任何线程档位得到结果"}

    def execute(self, hosts: List[str]) -> StepResult:
        """执行Sysbench CPU测试"""
        # 并行运行测试
        self.logger.info("开始并行运行Sysbench CPU测试...")
        results = self._run_on_hosts_parallel(hosts, self._run_test_on_host)

        success_count = sum(1 for r in results.values() if r.get("success"))

        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS if success_count == len(results) else StepStatus.FAILED,
            message=f"Sysbench CPU测试完成，成功: {success_count}/{len(results)}",
            host_results=results
        )

    def post_check(self, hosts: List[str]) -> bool:
        """验证测试结果"""
        result_dir = self._get_result_dir()
        for host in hosts:
            check_cmd = f"ls {result_dir}/sysbench_*.log >/dev/null 2>&1"
            result = self.execute_on_host(host, check_cmd)
            if not result.get("success"):
                return False
        return True
