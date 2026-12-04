"""Stream a disk from a source to a sink through Ferry, hashing as it goes.

The machine running Ferry relays the bytes but stores nothing. The SHA-256
of exactly what was read from the source is computed on the fly, so the
destination copy can be checked against it end to end.
"""

from __future__ import annotations

import hashlib
import shlex
import subprocess
import time

from .events import Cancelled, Events

CHUNK = 4 * 1024 * 1024


def relay(src, sink_write, size: int, label: str, ev: Events, also=()) -> str:
    """Copy `size` bytes from file-like `src` to callable `sink_write`. Returns sha256 hex.

    `also`: extra hash objects updated with the same bytes."""
    h = hashlib.sha256()
    done = 0
    buf = bytearray(CHUNK)
    view = memoryview(buf)
    last = 0.0
    ev.progress(label, 0, size)
    while done < size:
        if ev.is_cancelled():
            raise Cancelled("Cancelled by user")
        want = min(CHUNK, size - done)
        got = 0
        while got < want:
            n = src.readinto(view[got:want]) if hasattr(src, "readinto") else _read_into(src, view[got:want])
            if not n:
                break
            got += n
        if got == 0:
            break
        h.update(view[:got])
        for x in also:
            x.update(view[:got])
        sink_write(bytes(view[:got]))
        done += got
        now = time.time()
        if now - last > 0.5:
            ev.progress(label, done, size)
            last = now
    if done != size:
        raise RuntimeError(f"{label}: source ended early ({done} of {size} bytes)")
    ev.progress(label, size, size)
    return h.hexdigest()


def _read_into(src, mv) -> int:
    data = src.read(len(mv))
    mv[: len(data)] = data
    return len(data)


class SSHFileSink:
    """Write a stream into a file on a Linux host through the system ssh client (fast, C-speed)."""

    def __init__(self, host: str, user: str, path: str, key: str | None = None, port: int = 22, sparse: bool = True):
        from .paths import popen_kwargs
        from .sshhelper import AskpassEnv, node_ssh_args

        args, passphrase = node_ssh_args(host, user, port, key)
        self.askpass = AskpassEnv(passphrase)
        # umask 077: the staged disk image is readable by root only
        remote = f"umask 077; dd of={shlex.quote(path)} bs=4M iflag=fullblock {'conv=sparse ' if sparse else ''}status=none"
        self.p = subprocess.Popen(args + [remote], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, bufsize=0, env=self.askpass.env(), **popen_kwargs())

    def write(self, data: bytes) -> None:
        try:
            self.p.stdin.write(data)
        except BrokenPipeError as e:
            raise RuntimeError(f"destination write failed: {self.p.stderr.read().decode(errors='replace')[:400]}") from e

    def close(self) -> None:
        self.p.stdin.close()
        code = self.p.wait()
        self.askpass.cleanup()
        if code != 0:
            raise RuntimeError(f"destination write failed ({code}): {self.p.stderr.read().decode(errors='replace')[:400]}")

    def abort(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.askpass.cleanup()
