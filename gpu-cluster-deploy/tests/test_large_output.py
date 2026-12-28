"""
SSH 命令输出超过通道窗口时不能死锁（2026-12-23）

现场：步骤 44 跑完 gpu_burn 后用 cat 读回 6.5 MB 的日志，命令一直不返回。
原因是先等退出码再读输出：输出超过 SSH 通道窗口后对端被写满，退出码再也发不出来。
"""

import socket
from unittest.mock import Mock

from src.ssh_manager import SSHConnection

MB = 1024 * 1024


class SimulatedServer:
    """按 sshd 的行为模拟一条命令：输出被读走之前，不会给出退出码"""

    def __init__(self, out=b"", err=b"", code=0):
        self.out, self.err, self.code = out, err, code
        self.drained = set()

    def _consume(self, which):
        self.drained.add(which)
        return self.out if which == "out" else self.err

    def recv_exit_status(self):
        if "out" not in self.drained or "err" not in self.drained:
            raise AssertionError("输出还没读完就来取退出码：在真实服务器上这里会一直等下去")
        return self.code

    def pipes(self):
        channel = Mock()
        channel.recv_exit_status.side_effect = self.recv_exit_status
        stdout, stderr = Mock(), Mock()
        stdout.channel = channel
        stdout.read.side_effect = lambda: self._consume("out")
        stderr.read.side_effect = lambda: self._consume("err")
        return Mock(), stdout, stderr


def connection_for(pipes):
    conn = SSHConnection(host="10.81.215.2", port=22, username="root", password="x")
    conn.client = Mock()
    conn.client.exec_command.return_value = pipes
    conn._connected = True
    return conn


class TestLargeCommandOutput:
    def test_stdout_larger_than_the_channel_window(self):
        server = SimulatedServer(out=b"x" * (6 * MB + 504409))       # 现场 gpu_burn 日志的大小

        result = connection_for(server.pipes()).execute("cat gpuburn_tc.log", timeout=30)

        assert result.success is True and result.exit_code == 0
        assert len(result.stdout) == 6 * MB + 504409

    def test_large_stderr_does_not_block_stdout(self):
        server = SimulatedServer(out=b"ok\n" * MB, err=b"warn\n" * MB, code=3)

        result = connection_for(server.pipes()).execute("build.sh", timeout=30)

        assert result.exit_code == 3 and result.success is False
        assert len(result.stdout) == 3 * MB and len(result.stderr) == 5 * MB

    def test_timeout_is_still_reported(self):
        pipes = SimulatedServer().pipes()
        pipes[1].read.side_effect = socket.timeout()        # stdout.read() 在超时时间内没等到数据

        result = connection_for(pipes).execute("sleep 1000", timeout=3)

        assert result.success is False and result.exit_code == -1
        assert result.stderr == "命令执行超时 (3s)"

    def test_empty_output_and_non_zero_exit(self):
        server = SimulatedServer(code=2)

        result = connection_for(server.pipes()).execute("false", timeout=5)

        assert result.exit_code == 2 and result.stdout == "" and result.stderr == ""
