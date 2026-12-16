"""A small read-only NBD client, and the command that serves one disk on a Proxmox node.

Why NBD: a Proxmox disk can be a qcow2 file, a raw file, a VMDK, an LVM volume or a ZFS volume. `qemu-nbd` reads
all of them and hands out the disk's content as plain bytes; `qemu-img` cannot write to a pipe. Ferry starts
`qemu-nbd --read-only` on the node for one disk, talks to it through `socat` on the SSH channel, and reads the
disk from the first byte to the last. Nothing is written on the node except a socket in a private folder under
/run, which is removed when the copy ends or the connection drops.

The client speaks the fixed newstyle handshake with NBD_OPT_EXPORT_NAME and simple replies: the oldest form every
qemu-nbd understands.
"""

from __future__ import annotations

import shlex
import struct

NBDMAGIC = b"NBDMAGIC"
IHAVEOPT = b"IHAVEOPT"
REQUEST_MAGIC = 0x25609513
REPLY_MAGIC = 0x67446698
OPT_EXPORT_NAME = 1
CMD_READ, CMD_DISC = 0, 2
FLAG_FIXED_NEWSTYLE, FLAG_NO_ZEROES = 1, 2
MAX_READ = 4 * 1024 * 1024          # per request; servers accept up to 32 MiB


class NBDError(RuntimeError):
    pass


def serve_command(path: str, fmt: str, base: str = "/run") -> str:
    """Shell command for the node: serve `path` read-only over a private unix socket and connect this command's
    stdin/stdout to it. qemu-nbd leaves when the client does; the folder is removed on every way out. Exit code
    98 with qemu-nbd's own message on stderr when the disk can't be opened (for example: the VM is running and
    holds its lock)."""
    if fmt not in ("raw", "qcow2", "vmdk"):
        raise ValueError(f"disk format {fmt!r} is not one Ferry reads")
    p, b = shlex.quote(path), shlex.quote(base.rstrip("/") + "/ferry-nbd.XXXXXX")
    return (
        f"umask 077; d=$(mktemp -d {b}) || exit 97; s=$d/s; "
        f"qemu-nbd --read-only --format={fmt} --socket=\"$s\" {p} >/dev/null 2>\"$d/err\" & p=$!; "
        "i=0; while [ ! -S \"$s\" ] && [ $i -lt 150 ] && kill -0 $p 2>/dev/null; do sleep 0.1; i=$((i+1)); done; "
        "if [ ! -S \"$s\" ]; then cat \"$d/err\" >&2; kill $p 2>/dev/null; rm -rf \"$d\"; exit 98; fi; "
        "socat -b1048576 - UNIX-CONNECT:\"$s\" 2>\"$d/serr\"; rc=$?; "
        # qemu-nbd's own words say why (a missing file, a lock held by the running VM); socat's only say 'refused'
        "if [ -s \"$d/err\" ]; then cat \"$d/err\" >&2; else cat \"$d/serr\" >&2; fi; "
        "kill $p 2>/dev/null; wait $p 2>/dev/null; rm -rf \"$d\"; exit $rc"
    )


class Reader:
    """Sequential reader over a socket-like object (`sendall`, `recv`): a paramiko channel, or a socket.

    File-like enough for transfer.relay: `read(n)`, `readinto(view)`, `size`, and a context manager."""

    def __init__(self, sock, on_close=None, describe_failure=None):
        self.sock, self._on_close, self._why = sock, on_close, describe_failure
        self.pos, self._handle, self.closed = 0, 0, False
        try:
            self._handshake()
        except BaseException:
            self.close(polite=False)
            raise

    # ------------------------------------------------------------ wire
    def _exact(self, n: int) -> bytes:
        parts, got = [], 0
        while got < n:
            chunk = self.sock.recv(min(n - got, 1 << 20))
            if not chunk:
                why = (self._why() if self._why else "") or "the connection ended"
                raise NBDError(f"The disk could not be read on the node: {why.strip()[:400]}")
            parts.append(chunk)
            got += len(chunk)
        return b"".join(parts)

    def _handshake(self) -> None:
        if self._exact(8) != NBDMAGIC or self._exact(8) != IHAVEOPT:
            raise NBDError("The node did not answer like an NBD server")
        (server_flags,) = struct.unpack(">H", self._exact(2))
        if not server_flags & FLAG_FIXED_NEWSTYLE:
            raise NBDError("The NBD server on the node is too old for Ferry")
        no_zeroes = bool(server_flags & FLAG_NO_ZEROES)
        self.sock.sendall(struct.pack(">I", FLAG_FIXED_NEWSTYLE | (FLAG_NO_ZEROES if no_zeroes else 0)))
        self.sock.sendall(IHAVEOPT + struct.pack(">II", OPT_EXPORT_NAME, 0))      # the default export, name ""
        self.size, _flags = struct.unpack(">QH", self._exact(10))
        if not no_zeroes:
            self._exact(124)

    # ------------------------------------------------------------ reading
    def readinto(self, view) -> int:
        want = min(len(view), MAX_READ, self.size - self.pos)
        if want <= 0:
            return 0
        self._handle += 1
        self.sock.sendall(struct.pack(">IHHQQI", REQUEST_MAGIC, 0, CMD_READ, self._handle, self.pos, want))
        magic, error, handle = struct.unpack(">IIQ", self._exact(16))
        if magic != REPLY_MAGIC or handle != self._handle:
            raise NBDError("The NBD answer from the node is out of step; the copy was stopped")
        if error:
            raise NBDError(f"The node reported read error {error} at byte {self.pos}")
        got = 0
        while got < want:
            chunk = self.sock.recv(min(want - got, 1 << 20))
            if not chunk:
                raise NBDError(f"The connection to the node ended at byte {self.pos + got} of {self.size}")
            view[got:got + len(chunk)] = chunk
            got += len(chunk)
        self.pos += want
        return want

    def read(self, n: int = MAX_READ) -> bytes:
        buf = bytearray(min(n, MAX_READ))
        got = self.readinto(memoryview(buf))
        return bytes(buf[:got])

    # ------------------------------------------------------------ leaving
    def close(self, polite: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if polite:
                self.sock.sendall(struct.pack(">IHHQQI", REQUEST_MAGIC, 0, CMD_DISC, 0, 0, 0))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass
        if self._on_close:
            self._on_close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
