"""Small SSH helper used to run commands on hypervisor hosts."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path



class RemoteError(Exception):
    def __init__(self, cmd: str, code: int, stderr: str):
        super().__init__(f"`{cmd}` exited {code}: {stderr.strip()[:500]}")
        self.code = code
        self.stderr = stderr


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str


class SSH:
    def __init__(self, host: str, user: str, port: int = 22, key: str | None = None, password: str | None = None):
        from .paths import is_ferry_key, resolve_key
        from .trust import connect_ssh, paramiko_client

        # Only host keys the user approved are accepted (trust on first use); new or changed keys raise TrustError.
        self.client = paramiko_client(port)
        passphrase = None
        key = resolve_key(key)
        if is_ferry_key(key):
            from .sshkeys import key_passphrase

            passphrase = key_passphrase()
        connect_ssh(
            self.client, host, port,
            username=user,
            key_filename=str(Path(key).expanduser()) if key else None,
            passphrase=passphrase,
            password=password,
            # with a key or password configured, offer nothing else: not the user's own keys, not the SSH agent
            look_for_keys=key is None and password is None,
            allow_agent=key is None and password is None,
            timeout=20,
        )
        # keepalives make a dead link (node reboot, network drop) fail instead of hanging forever
        self.client.get_transport().set_keepalive(30)

    def run(self, cmd: str, check: bool = True, timeout: float | None = None) -> Result:
        _, out, err = self.client.exec_command(cmd, timeout=timeout)
        code = out.channel.recv_exit_status()
        res = Result(code, out.read().decode(errors="replace"), err.read().decode(errors="replace"))
        if check and code != 0:
            raise RemoteError(cmd, code, res.stderr or res.stdout)
        return res

    def run_cancellable(self, cmd: str, ev=None, check: bool = True) -> Result:
        """Run a long command; if the user presses Cancel, kill it on the host (its whole process group)."""
        import time

        from .events import Cancelled

        chan = self.client.get_transport().open_session()
        # -w: wait for the command and pass on its exit code. Without it setsid forks and returns 0
        # at once when it is a process-group leader (always the case under sshd), so the command
        # looked finished and successful before it had run.
        chan.exec_command(f"setsid -w bash -c {shlex.quote('echo $$; ' + cmd)}")
        out, err, pid = b"", b"", None
        while True:
            while chan.recv_ready():
                out += chan.recv(65536)
            while chan.recv_stderr_ready():
                err += chan.recv_stderr(65536)
            if pid is None and b"\n" in out:
                first, out = out.split(b"\n", 1)
                pid = first.strip().decode() or None
            # done only when the command has exited AND all its output has arrived
            if chan.exit_status_ready() and chan.eof_received and not chan.recv_ready() and not chan.recv_stderr_ready():
                break
            if ev is not None and ev.is_cancelled():
                if pid and pid.isdigit():
                    self.run(f"kill -TERM -- -{pid}", check=False)
                chan.close()
                raise Cancelled("Cancelled by user")
            time.sleep(0.5)
        code = chan.recv_exit_status()
        res = Result(code, out.decode(errors="replace"), err.decode(errors="replace"))
        if check and code != 0:
            raise RemoteError(cmd, code, res.stderr or res.stdout)
        return res

    def start(self, cmd: str, stdin_data: str | None = None):
        """Start a long command without waiting; returns its channel. `stdin_data` is sent on its standard
        input (for secrets: they never touch the host's disk or its process list)."""
        chan = self.client.get_transport().open_session()
        chan.set_combine_stderr(True)
        chan.exec_command(cmd)
        if stdin_data is not None:
            chan.sendall(stdin_data.encode())
            chan.shutdown_write()
        return chan

    def write_file(self, path: str, content: str, mode: int = 0o600) -> None:
        """Write a small file that is private from the moment it exists (umask 077), via stdin."""
        q = shlex.quote(path)
        stdin, out, err = self.client.exec_command(f"umask 077; cat > {q} && chmod {mode:o} {q}")
        stdin.write(content)
        stdin.channel.shutdown_write()
        if out.channel.recv_exit_status() != 0:
            raise RemoteError(f"write {path}", 1, err.read().decode(errors="replace"))

    def free_bytes(self, path: str) -> int:
        """Free bytes on the filesystem holding `path` (creates the dir if missing)."""
        q = shlex.quote(path)
        self.run(f"mkdir -p -m 700 {q} && chmod 700 {q}")
        out = self.run(f"df -B1 --output=avail {q} | tail -n1").stdout.strip()
        return int(out)

    def device_of(self, path: str) -> str:
        q = shlex.quote(path)
        return self.run(f"df --output=source {q} | tail -n1").stdout.strip()

    def close(self) -> None:
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
