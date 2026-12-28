"""
SSH 建连失败的诊断（全部离线，不连任何机器）

对应事故（2026-12-11，xihu-h200）：step 41 以部署用户 root 直连节点被拒，
日志里只有"无GPU，跳过测试 / 后置检查失败"。真正的原因（Authentication failed）
只打在控制台、没进部署日志，也没说清用的是哪个用户；"连不上"被当成了"查询结果是空"。
"""

import os
import re
import stat
import tempfile
import threading
from unittest.mock import Mock, patch

import pytest

from src.models.cluster import ClusterConfig, NodeConfig
from src.ssh_manager import SSHManager, SSHResult, _load_private_key
from src.steps.base import BaseStep, StepStatus
from src.steps.step_41_nccl_single_node import NCCLSingleNodeTest

HOST = "10.20.48.2"
GPU_COUNT_CMD = "nvidia-smi --query-gpu=count --format=csv,noheader 2>/dev/null | head -1"
AUTH_FAILED = "无法建立SSH连接: Authentication failed."


def _result(exit_code=0, stdout="", stderr=""):
    return SSHResult(success=exit_code == 0, exit_code=exit_code, stdout=stdout,
                     stderr=stderr, host=HOST, command="x")


def _make_step(step_cls=NCCLSingleNodeTest, *, login_user="ubuntu", deploy_user=None,
               node_key=None, proxy=True, responder=None):
    """构造一个步骤：ssh_manager 换成假的，命令结果由 responder 决定"""
    config = ClusterConfig(
        name="t", deploy_user=deploy_user,
        nodes=[NodeConfig(hostname="gpu02", ip=HOST, username=login_user, private_key=node_key)],
    )
    ssh = Mock()
    ssh.is_proxy_mode = proxy
    calls = []

    def execute_on_host(host, command, **kwargs):
        calls.append({"host": host, "command": command, **kwargs})
        if responder is None:
            return _result(stdout="8")
        return responder(host=host, command=command, **kwargs)

    ssh.execute_on_host = execute_on_host
    step = step_cls(config=config, ssh_manager=ssh, batch_executor=None, logger=Mock())
    return step, calls


def _logged(step):
    lines = []
    for level in ("info", "warning", "error"):
        for call in getattr(step.logger, level).call_args_list:
            lines.append(call.args[0] if call.args else "")
    return "\n".join(lines)


class TestConnectReason:
    """建连失败的原因要跟着结果走"""

    def test_missing_key_file_says_not_found(self):
        # 私钥文件不存在时要报"文件不存在"，不能报成"不支持的密钥类型"
        with pytest.raises(ValueError, match="私钥文件不存在"):
            _load_private_key("/nonexistent/__no_such_key__/id_rsa")

    def test_execute_on_host_carries_connect_reason(self):
        manager = SSHManager({"host": "jump", "username": "para01"})
        manager._jump_connected = True

        def fail_connect(self, timeout):
            self.last_error = "Authentication failed."
            return False

        with patch("src.ssh_manager.SSHConnection.connect", fail_connect):
            result = manager.execute_on_host(HOST, "id -un", username="root")

        assert result.exit_code == -1
        assert result.stderr == AUTH_FAILED

    def test_reason_is_per_thread(self):
        """并行执行时多个线程同时重连，原因不能互相覆盖"""
        manager = SSHManager()
        barrier = threading.Barrier(2)
        seen = {}

        def worker(tag):
            manager._set_connect_error(tag)
            barrier.wait()
            seen[tag] = manager._not_connected_stderr()

        threads = [threading.Thread(target=worker, args=(tag,)) for tag in ("A", "B")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert seen == {"A": "无法建立SSH连接: A", "B": "无法建立SSH连接: B"}

    def test_no_reason_gives_plain_message(self):
        manager = SSHManager({"host": "jump", "username": "para01"})
        manager._jump_connected = True
        with patch("src.ssh_manager.SSHConnection.connect", lambda self, timeout: False):
            result = manager.execute_on_host(HOST, "id -un", username="root")
        assert result.stderr == "无法建立SSH连接"


class TestNodePrivateKey:
    """步骤把节点配置的 private_key 原样交给 SSHManager，由它决定怎么用"""

    JUMP_KEY = "/home/para01/.ssh/id_rsa"

    def test_configured_path_is_passed_through(self):
        step, _ = _make_step(node_key=self.JUMP_KEY, proxy=True)
        assert step._get_login_private_key(HOST) == self.JUMP_KEY

    def test_no_key_configured(self):
        step, _ = _make_step()
        assert step._get_login_private_key(HOST) is None

    @pytest.mark.parametrize("proxy", [True, False])
    def test_execute_on_host_passes_configured_key(self, proxy):
        step, calls = _make_step(node_key=self.JUMP_KEY, proxy=proxy)
        step.execute_on_host(HOST, "id -un")
        assert calls[0]["username"] == "ubuntu"
        assert calls[0]["private_key"] == self.JUMP_KEY

    def test_gpu_host_filter_passes_configured_key(self):
        step, calls = _make_step(node_key=self.JUMP_KEY)
        step._get_gpu_hosts([HOST])
        assert calls[0]["private_key"] == self.JUMP_KEY


class _FakeSFTP:
    def __init__(self, files):
        self.files = files
        self.gets = []

    def get(self, remote, local):
        self.gets.append(remote)
        if remote not in self.files:
            raise IOError(2, "No such file")
        with open(local, "w") as f:
            f.write(self.files[remote])

    def close(self):
        pass


class _FakeJumpClient:
    def __init__(self, files=None):
        self.files = files or {}
        self.sftp = _FakeSFTP(self.files)

    def open_sftp(self):
        return self.sftp

    def close(self):
        pass


class TestJumphostPrivateKey:
    """PROXY 模式下节点的 private_key 是跳板机上的路径：取回本地副本再认证"""

    JUMP_KEY = "/home/para01/.ssh/id_rsa"

    @pytest.fixture(autouse=True)
    def _isolated_key_dir(self, tmp_path):
        # 取回的私钥副本落在 pytest 的临时目录里，不留在系统临时目录
        original = tempfile.mkdtemp
        with patch("src.ssh_manager.tempfile.mkdtemp",
                   side_effect=lambda prefix="": original(prefix=prefix, dir=str(tmp_path))):
            yield

    def _manager(self, files=None, jump_user="para01"):
        manager = SSHManager({"host": "jump", "username": jump_user,
                              "private_key": "/local/login_key"})
        manager.jump_client = _FakeJumpClient(files)
        manager._jump_connected = True
        return manager

    def _connect(self, manager, **kwargs):
        """连一次节点，返回建连时实际使用的私钥路径"""
        used = []

        def connect(conn, timeout):
            used.append(conn.private_key)
            conn._connected = True
            return True

        with patch("src.ssh_manager.SSHConnection.connect", connect):
            manager.get_connection(HOST, username="ubuntu", **kwargs)
        return used[0]

    def test_configured_key_is_fetched_from_jumphost(self):
        manager = self._manager({self.JUMP_KEY: "KEY"})
        used = self._connect(manager, private_key=self.JUMP_KEY)

        assert manager.jump_client.sftp.gets == [self.JUMP_KEY]
        assert os.path.basename(used) == "home_para01_.ssh_id_rsa"
        with open(used) as f:
            assert f.read() == "KEY"
        assert stat.S_IMODE(os.stat(used).st_mode) == 0o600

    def test_tilde_means_jumphost_user_home(self):
        manager = self._manager({"/root/.ssh/id_rsa": "KEY"}, jump_user="root")
        used = self._connect(manager, private_key="~/.ssh/id_rsa")
        assert manager.jump_client.sftp.gets == ["/root/.ssh/id_rsa"]
        with open(used) as f:
            assert f.read() == "KEY"

    def test_key_is_fetched_once(self):
        manager = self._manager({self.JUMP_KEY: "KEY"})
        self._connect(manager, private_key=self.JUMP_KEY)
        with patch("src.ssh_manager.SSHConnection.connect", lambda conn, timeout: True):
            manager.get_connection("10.20.48.3", username="ubuntu", private_key=self.JUMP_KEY)
        assert len(manager.jump_client.sftp.gets) == 1

    def test_unreadable_key_falls_back_to_detected_key(self):
        # 存量配置里的路径未必和跳板机上的文件对得上，不能因此连不上
        manager = self._manager(files={})
        manager._default_private_key = "/tmp/auto_detected_key"
        assert self._connect(manager, private_key=self.JUMP_KEY) == "/tmp/auto_detected_key"

    def test_auto_detected_copy_is_reused(self):
        manager = self._manager({self.JUMP_KEY: "KEY"})
        manager._jumphost_keys[self.JUMP_KEY] = "/tmp/already_fetched"
        assert self._connect(manager, private_key=self.JUMP_KEY) == "/tmp/already_fetched"
        assert manager.jump_client.sftp.gets == []

    def test_direct_mode_uses_path_as_is(self):
        # DIRECT 模式工具就跑在跳板机上，本来就是本机路径
        manager = SSHManager()
        manager._jump_connected = True
        with patch("src.ssh_manager.SSHConnection.connect", lambda conn, timeout: True):
            assert manager._loadable_private_key(self.JUMP_KEY) == self.JUMP_KEY

    def test_local_keys_are_not_fetched(self):
        manager = self._manager()
        manager._default_private_key = "/tmp/auto_detected_key"
        assert self._connect(manager) == "/tmp/auto_detected_key"
        assert self._connect(manager, private_key="/tmp/auto_detected_key") == "/tmp/auto_detected_key"
        assert self._connect(manager, private_key="/local/login_key") == "/local/login_key"
        assert manager.jump_client.sftp.gets == []

    def test_password_only_connection_gets_no_key(self):
        manager = self._manager()
        manager._default_private_key = "/tmp/auto_detected_key"
        assert self._connect(manager, password="secret") is None

    def test_disconnect_removes_local_copies(self):
        manager = self._manager({self.JUMP_KEY: "KEY"})
        used = self._connect(manager, private_key=self.JUMP_KEY)
        manager.disconnect_jumphost()
        assert not os.path.exists(used)
        assert manager._jumphost_keys == {}


class TestBatchExecutorNodeAuth:
    def test_returns_configured_key_even_with_jumphost(self):
        from src.batch_executor import BatchExecutor
        from src.models.cluster import JumphostConfig

        executor = BatchExecutor(config=ClusterConfig(
            jumphost=JumphostConfig(host="jump", port=22),
            nodes=[NodeConfig(hostname="gpu02", ip=HOST, username="ubuntu",
                              private_key="/home/para01/.ssh/id_rsa")],
        ))
        assert executor._get_node_auth(HOST) == ("ubuntu", None, "/home/para01/.ssh/id_rsa")


class TestConnectFailureLog:
    """建连失败时日志要写清：哪个用户、哪把钥匙、什么原因、怎么办"""

    def test_deploy_user_rejected_gives_deploy_user_hint(self):
        """事故现场：登录用户 ubuntu，部署用户 root，root 没配免密"""
        step, calls = _make_step(deploy_user="root", responder=lambda **kw: _result(-1, stderr=AUTH_FAILED))
        step.execute_on_host(HOST, GPU_COUNT_CMD)

        assert calls[0]["username"] == "root"
        errors = "\n".join(c.args[0] for c in step.logger.error.call_args_list)
        assert "用户 root" in errors
        assert "跳板机私钥" in errors
        assert "原因: Authentication failed." in errors
        assert "把 cluster.deploy_user 改成登录用户 ubuntu" in errors

    def test_missing_key_file_gives_key_hint(self):
        stderr = f"无法建立SSH连接: 私钥文件不存在: {TestNodePrivateKey.JUMP_KEY}"
        step, _ = _make_step(responder=lambda **kw: _result(-1, stderr=stderr))
        step.execute_on_host(HOST, GPU_COUNT_CMD)

        errors = "\n".join(c.args[0] for c in step.logger.error.call_args_list)
        assert "原因: 私钥文件不存在" in errors
        assert "有跳板机时填跳板机上的路径" in errors

    def test_login_user_rejected_gives_generic_hint(self):
        step, _ = _make_step(responder=lambda **kw: _result(-1, stderr=AUTH_FAILED))
        step.execute_on_host(HOST, GPU_COUNT_CMD)

        errors = "\n".join(c.args[0] for c in step.logger.error.call_args_list)
        assert "用户 ubuntu" in errors
        assert "检查节点的登录用户和密钥" in errors
        assert "step 0d" not in errors

    def test_no_hint_for_other_reasons(self):
        step, _ = _make_step(responder=lambda **kw: _result(-1, stderr="无法建立SSH连接: timed out"))
        step.execute_on_host(HOST, GPU_COUNT_CMD)

        errors = "\n".join(c.args[0] for c in step.logger.error.call_args_list)
        assert "原因: timed out" in errors
        assert "处理:" not in errors

    def test_normal_command_failure_is_not_a_connect_failure(self):
        """命令执行了但失败：不是连接问题，不该出这段日志"""
        step, _ = _make_step(responder=lambda **kw: _result(1, stderr="nvidia-smi: command not found"))
        step.execute_on_host(HOST, GPU_COUNT_CMD)
        assert step.logger.error.call_args_list == []


class TestAssertConnected:
    def test_raises_only_when_command_never_ran(self):
        step, _ = _make_step()
        with pytest.raises(RuntimeError, match=re.escape(AUTH_FAILED)):
            step._assert_connected(HOST, _result(-1, stderr=AUTH_FAILED))
        with pytest.raises(RuntimeError, match="SSH连接未建立"):
            step._assert_connected(HOST, _result(-1, stderr="SSH连接未建立"))
        step._assert_connected(HOST, _result(1, stderr="some error"))   # 执行了但失败
        step._assert_connected(HOST, _result(0, stdout="8"))

    def test_accepts_dict_and_ssh_result(self):
        step, _ = _make_step()
        assert step._is_not_connected({"success": False, "exit_code": -1, "stderr": AUTH_FAILED})
        assert step._is_not_connected(_result(-1, stderr=AUTH_FAILED))
        assert not step._is_not_connected({"success": False, "exit_code": -1, "stderr": "command timeout"})


class TestStep41Regression:
    # 事故回归：SSH 连不上时不能报成"无GPU，跳过测试"

    def _auth_failed_as_root(self):
        return _make_step(deploy_user="root", responder=lambda **kw: _result(-1, stderr=AUTH_FAILED))

    def test_step_fails_with_real_reason(self):
        step, _ = self._auth_failed_as_root()
        result = step.run([HOST])

        assert result.status == StepStatus.FAILED
        assert AUTH_FAILED in result.message
        assert "后置检查失败" not in result.message

    def test_log_never_says_no_gpu(self):
        step, _ = self._auth_failed_as_root()
        step.run([HOST])
        logged = _logged(step)
        assert "无GPU" not in logged
        assert "没有GPU节点" not in logged
        assert "把 cluster.deploy_user 改成登录用户 ubuntu" in logged

    def test_base_gpu_host_filter_also_fails_loudly(self):
        """step 40/42/44/45 用的是基类的 _get_gpu_hosts"""
        step, _ = _make_step()
        step.ssh_manager.execute_on_host = lambda *a, **kw: _result(-1, stderr=AUTH_FAILED)
        with pytest.raises(RuntimeError, match=re.escape("Authentication failed")):
            step._get_gpu_hosts([HOST])

    def test_node_without_gpu_is_still_skipped(self):
        """真的没有 GPU（命令执行了、输出为空）才是跳过"""
        step, _ = _make_step(responder=lambda **kw: _result(stdout=""))
        result = step.run([HOST])
        assert result.status == StepStatus.SKIPPED
        assert "没有GPU节点" in result.message

    def test_gpu_node_is_detected(self):
        step, _ = _make_step()   # 默认回 8
        assert step._get_gpu_hosts([HOST]) == [HOST]
        assert step._get_gpu_count(HOST) == 8
