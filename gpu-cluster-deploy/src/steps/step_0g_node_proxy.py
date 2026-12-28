"""
步骤0g: 配置节点侧联网代理

节点自己发起的联网只有两类：
1. apt（各步骤的 apt-get update/install）—— 本步骤写 /etc/apt/apt.conf.d/95proxy
2. smart_download 在节点上的 wget/curl（step 23 fabricmanager 在线下载）—— 由 base.py 注入环境变量

大文件（CUDA/驱动/OFED/NCCL）由控制机下载后分发，不占节点网络，不走代理。

address 通常直接填用户提供的长期有效代理；工具是 address 的纯消费者，
不在任何机器上安装代理服务，尤其不动跳板机（k8s管理节点）。
cluster.yaml 未配置 node_proxy.address 时本步骤整体跳过，节点保持直连。
"""

from typing import List
from src.steps.base import BaseStep, StepResult, StepStatus


class NodeProxySetup(BaseStep):
    """配置节点侧联网代理（apt）"""

    step_id = "0g"
    step_name = "配置节点联网代理"
    step_description = "为节点的apt配置联网代理（node_proxy.address 指向的代理）"
    requires_sudo = True
    supports_batch = True

    APT_PROXY_FILE = "/etc/apt/apt.conf.d/95proxy"

    def _get_proxy(self):
        """从配置获取代理设置，未配置返回 None"""
        if self.config and hasattr(self.config, 'node_proxy'):
            proxy = self.config.node_proxy
            if proxy and getattr(proxy, 'enabled', False):
                return proxy
        return None

    def _apt_conf_content(self, proxy) -> str:
        """生成 apt 代理配置内容（http 代理同时承载 https 的 CONNECT 隧道）"""
        return (
            f'Acquire::http::Proxy "{proxy.address}";\n'
            f'Acquire::https::Proxy "{proxy.address}";\n'
        )

    def is_configured(self, host: str) -> tuple:
        """
        检查节点代理是否已配置

        Args:
            host: 主机地址

        Returns:
            tuple[bool, str]: (是否已配置, 检查详情)
        """
        proxy = self._get_proxy()
        if not proxy:
            # 未启用代理 = 明确无需动作
            return True, "未配置node_proxy，节点直连，跳过"

        result = self.execute_on_host(
            host,
            f"grep -qF 'Acquire::http::Proxy \"{proxy.address}\"' {self.APT_PROXY_FILE} 2>/dev/null "
            f"&& echo 'yes' || echo 'no'",
            sudo=True
        )
        if result.get("stdout", "").strip() == "yes":
            return True, f"apt代理已配置: {proxy.address}"

        return False, f"apt代理未配置（{self.APT_PROXY_FILE} 缺少 {proxy.address}）"

    def execute(self, hosts: List[str]) -> StepResult:
        """执行代理配置"""
        proxy = self._get_proxy()
        if not proxy:
            self.logger.info("未配置node_proxy，节点直连，跳过")
            return StepResult(
                step_id=self.step_id,
                step_name=self.step_name,
                status=StepStatus.SKIPPED,
                message="未配置node_proxy，跳过（如需节点走代理，在cluster.yaml添加node_proxy.address）"
            )

        self.logger.info(f"配置节点apt代理: {proxy.address}")

        # 幂等写入：只写自己的95proxy文件，不碰apt其他配置；地址已存在则不重写
        content = self._apt_conf_content(proxy)
        write_cmd = (
            f"if grep -qF 'Acquire::http::Proxy \"{proxy.address}\"' {self.APT_PROXY_FILE} 2>/dev/null; then "
            f"echo 'already_configured'; "
            f"else "
            f"printf '%s\\n' '{content.strip()}' > {self.APT_PROXY_FILE} && echo 'configured'; "
            f"fi"
        )
        result = self.execute_batch(hosts, write_cmd, sudo=True)

        results = {}
        failed_hosts = []
        for host, res in result.results.items():
            stdout = res.stdout.strip() if res.stdout else ""
            if res.success and stdout in ("configured", "already_configured"):
                results[host] = {"success": True, "action": stdout}
            else:
                # 写入失败时把 stderr 落日志（原则17）
                self.logger.error(
                    f"[{host}] 写入apt代理失败: exit={getattr(res, 'exit_code', '?')}, "
                    f"stderr={res.stderr[:300] if res.stderr else '(空)'}"
                )
                results[host] = {"success": False, "error": "写入apt代理文件失败"}
                failed_hosts.append(host)

        if failed_hosts:
            return StepResult(
                step_id=self.step_id,
                step_name=self.step_name,
                status=StepStatus.FAILED,
                message=f"节点代理配置失败: {failed_hosts}",
                host_results=results
            )

        # 验证闭环（原则3）：经代理跑一次 apt-get update，走不通立刻暴露而不是静默"成功"
        verify_cmd = "apt-get update -qq >/dev/null 2>&1 && echo 'PROXY_OK' || echo 'PROXY_FAIL'"
        verify_result = self.execute_batch(hosts, verify_cmd, sudo=True)
        for host, res in verify_result.results.items():
            if res.stdout and "PROXY_FAIL" in res.stdout:
                self.logger.warning(
                    f"[{host}] apt-get update 经代理失败，请检查代理 {proxy.address} 在节点上是否可达"
                )

        return StepResult(
            step_id=self.step_id,
            step_name=self.step_name,
            status=StepStatus.SUCCESS,
            message=f"节点apt代理配置完成: {proxy.address}",
            host_results=results
        )

    def post_check(self, hosts: List[str]) -> bool:
        """验证apt代理配置"""
        proxy = self._get_proxy()
        if not proxy:
            return True
        cmd = f"grep -qF 'Acquire::http::Proxy \"{proxy.address}\"' {self.APT_PROXY_FILE}"
        result = self.execute_batch(hosts, cmd, sudo=True)
        return all(r.success for r in result.results.values())
