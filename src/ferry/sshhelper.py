"""Shared bits for running the system OpenSSH client (ssh / ssh.exe) from Ferry.

Secrets (an ESX password, or the passphrase of Ferry's key) reach ssh through a
tiny askpass helper that prints $FERRY_SSH_PW, so they are never written to disk
or put on a command line.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile

from .paths import WINDOWS, ferry_key, known_hosts, ssh_binary


def write_askpass(folder: str) -> str:
    if WINDOWS:
        if getattr(sys, "frozen", False):
            helper = os.path.join(os.path.dirname(sys.executable), "ferry-askpass.exe")
            if os.path.exists(helper):
                return helper
        path = os.path.join(folder, "askpass.cmd")
        with open(path, "w") as fh:
            fh.write(f'@"{sys.executable}" -c "import os,sys;sys.stdout.write(os.environ[\'FERRY_SSH_PW\']+chr(10))"\r\n')
        return path
    path = os.path.join(folder, "askpass.sh")
    with open(path, "w") as fh:
        fh.write('#!/bin/sh\nprintf "%s\\n" "$FERRY_SSH_PW"\n')
    os.chmod(path, stat.S_IRWXU)
    return path


class AskpassEnv:
    """Environment for an ssh child process that answers its password/passphrase prompt with `secret`."""

    def __init__(self, secret: str | None):
        self.secret = secret
        self.dir = tempfile.mkdtemp(prefix="ferry-")
        self.helper = write_askpass(self.dir) if secret is not None else None

    def env(self) -> dict:
        env = dict(os.environ)
        if self.secret is not None:
            env.update(SSH_ASKPASS=self.helper, SSH_ASKPASS_REQUIRE="force", FERRY_SSH_PW=self.secret, FERRY_ASKPASS="1")
            if not WINDOWS:
                env.setdefault("DISPLAY", ":0")
        return env

    def cleanup(self) -> None:
        import shutil

        shutil.rmtree(self.dir, ignore_errors=True)


def node_ssh_args(host: str, user: str, port: int, key: str | None) -> tuple[list[str], str | None]:
    """ssh arguments for a Proxmox node whose host key Ferry already trusts. Returns (args, key passphrase)."""
    args = [ssh_binary(), "-o", f"UserKnownHostsFile={known_hosts()}", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
            "-o", "PreferredAuthentications=publickey", "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no", "-p", str(port)]
    passphrase = None
    if key:
        args += ["-o", "IdentitiesOnly=yes", "-i", os.path.expanduser(key)]
        if os.path.abspath(os.path.expanduser(key)) == os.path.abspath(str(ferry_key())):
            from .sshkeys import key_passphrase

            passphrase = key_passphrase()
    else:
        args += ["-o", "BatchMode=yes"]
    return args + [f"{user}@{host}"], passphrase
