"""Small SSH helper used to run commands on hypervisor hosts."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path

import paramiko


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
        self.client = paramiko.SSHClient()
        self.client.load_system_host_keys()
        # Lab hypervisors are often not in known_hosts yet; warn rather than fail.
        self.client.set_missing_host_key_policy(paramiko.WarningPolicy())
        self.client.connect(
            host,
            port=port,
            username=user,
            key_filename=str(Path(key).expanduser()) if key else None,
            password=password,
            look_for_keys=key is None,
            timeout=20,
        )

    def run(self, cmd: str, check: bool = True, timeout: float | None = None) -> Result:
        _, out, err = self.client.exec_command(cmd, timeout=timeout)
        code = out.channel.recv_exit_status()
        res = Result(code, out.read().decode(errors="replace"), err.read().decode(errors="replace"))
        if check and code != 0:
            raise RemoteError(cmd, code, res.stderr or res.stdout)
        return res

    def start(self, cmd: str):
        """Start a long command without waiting; returns its channel."""
        chan = self.client.get_transport().open_session()
        chan.set_combine_stderr(True)
        chan.exec_command(cmd)
        return chan

    def write_file(self, path: str, content: str, mode: int = 0o600) -> None:
        sftp = self.client.open_sftp()
        try:
            with sftp.file(path, "w") as fh:
                fh.write(content)
            sftp.chmod(path, mode)
        finally:
            sftp.close()

    def free_bytes(self, path: str) -> int:
        """Free bytes on the filesystem holding `path` (creates the dir if missing)."""
        q = shlex.quote(path)
        self.run(f"mkdir -p {q}")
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
