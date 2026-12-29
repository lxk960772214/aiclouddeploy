"""
步骤 0a: 节点连通性测试

只确认能不能登录每一台节点，不做任何配置：节点上只执行一条查询命令
（打印主机名和当前用户），不写文件、不装软件、不使用 sudo。
每次运行都执行；是阶段 2（系统检查）的第一步，也可以用 --step 0a 单独执行。
"""

import time
from typing import List, Dict, Any

from src.steps.base import BaseStep, StepResult, StepStatus


class NodeConnectivityTest(BaseStep):
    """节点连通性测试（只读）"""

    step_id = "0a"
    step_name = "节点连通性测试"
    step_description = "登录每台节点执行一条查询命令，确认连通性（只读，不做任何配置）"
    requires_sudo = False
    supports_batch = False
    timeout = 30
    # 每次运行都要重新探测，没有"已配置"状态
    skip_if_configured = False

    # 成功以原样看到这一行为准（肯定式判定），不拿"连接建立"或"退出码为 0"代替
    MARKER = "connectivity_ok=yes"
    PROBE = f"echo '{MARKER}' && hostname && id -un"

    def execute(self, hosts: List[str]) -> StepResult:
        """逐台登录探测。任何一台登录不上，整步就是失败"""
        host_results: Dict[str, Dict[str, Any]] = {}
        errors = []

        for host in hosts:
            entry = self._probe_host(host)
            host_results[host] = entry
            if entry["ok"]:
                self.logger.info(
                    f"[{host}] 可登录: 主机名 {entry['hostname']}，用户 {entry['user']}，"
                    f"耗时 {entry['elapsed_ms']} ms"
                )
            else:
                self.logger.error(f"[{host}] 登录失败: {entry['error']}")
                errors.append(f"{host}: {entry['error']}")

        reachable = sum(1 for entry in host_results.values() if entry["ok"])
        message = f"节点连通性测试完成，可登录: {reachable}/{len(hosts)}"
        if not hosts:
            self.logger.warning("没有需要检查的节点")
            return self._result(StepStatus.SUCCESS, message, {}, [])

        if errors:
            return self._result(StepStatus.FAILED, message, host_results, errors)
        return self._result(StepStatus.SUCCESS, message, host_results, [])

    def _probe_host(self, host: str) -> Dict[str, Any]:
        """登录一台节点并执行探测命令。

        分别以登录用户和部署用户各探测一次，两者相同时只探测一次：后续步骤都是以
        部署用户登录的，登录用户能连上不代表部署用户也能（2026-12-11）。
        """
        entry: Dict[str, Any] = {"ok": False}
        login_user = self._get_login_user(host)
        deploy_user = self._get_deploy_user(host)

        identities = [("登录用户", login_user, True)]
        if deploy_user != login_user:
            identities.append(("部署用户", deploy_user, False))

        for label, user, use_login_user in identities:
            started = time.perf_counter()
            result = self.execute_on_host(host, self.PROBE, use_login_user=use_login_user)
            entry["elapsed_ms"] = int((time.perf_counter() - started) * 1000)

            if self._is_not_connected(result):
                entry["error"] = f"{label} {user} 登录失败: {result.get('stderr')}"
                return entry

            # 输出的三行依次是标记、主机名、实际生效的用户名
            lines = [line.strip() for line in result.get("stdout", "").split("\n") if line.strip()]
            if not result["success"] or len(lines) < 3 or lines[0] != self.MARKER:
                stderr = str(result.get("stderr") or "").strip() or "无输出"
                entry["error"] = (
                    f"{label} {user} 的探测命令没有正常返回（退出码 {result.get('exit_code')}）: {stderr}"
                )
                return entry

            entry.update(hostname=lines[1], user=lines[2])
            if lines[2] != user:
                # 登录后被切换成了别的用户（如 sshd 的 ForceCommand、Match 配置）
                self.logger.warning(f"[{host}] 以 {label} {user} 登录后，实际用户是 {lines[2]}")

        entry["ok"] = True
        return entry

    def _result(self, status: StepStatus, message: str, host_results: Dict[str, Any], errors: List[str]) -> StepResult:
        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=status,
            message=message,
            errors=errors,
            host_results=host_results
        )

    def is_configured(self, host: str) -> tuple:
        """连通性测试没有需要保持的配置"""
        return False, "连通性测试为只读检查，每次都执行"

    def post_check(self, hosts: List[str]) -> bool:
        """本步骤不做配置，没有需要验证的结果"""
        return True
