"""Fixed VHD footer.

A fixed-size VHD is the raw disk image followed by a 512-byte footer. Ferry
streams the raw disk to the Hyper-V host, appends this footer, and then lets
Windows' own Convert-VHD turn it into a dynamic VHDX. No conversion tools are
needed on Windows.

Spec: Microsoft "Virtual Hard Disk Image Format Specification" v1.0.
"""

from __future__ import annotations

import struct
import time
import uuid

VHD_EPOCH = 946684800  # 2000-01-01T00:00:00Z


def chs(size_bytes: int) -> tuple[int, int, int]:
    total = size_bytes // 512
    if total > 65535 * 16 * 255:
        total = 65535 * 16 * 255
    if total >= 65535 * 16 * 63:
        spt, heads = 255, 16
        cth = total // spt
    else:
        spt = 17
        cth = total // spt
        heads = (cth + 1023) // 1024
        if heads < 4:
            heads = 4
        if cth >= heads * 1024 or heads > 16:
            spt, heads = 31, 16
            cth = total // spt
        if cth >= heads * 1024:
            spt, heads = 63, 16
            cth = total // spt
    return cth // heads, heads, spt


def footer(size_bytes: int, timestamp: int | None = None, uid: bytes | None = None) -> bytes:
    if size_bytes % 512:
        raise ValueError("disk size must be a multiple of 512 bytes")
    ts = int((timestamp if timestamp is not None else time.time()) - VHD_EPOCH) & 0xFFFFFFFF
    c, h, s = chs(size_bytes)
    head = struct.pack(
        ">8sIIQI4sI4sQQHBBI",
        b"conectix",
        0x00000002,            # features: reserved bit always set
        0x00010000,            # file format version 1.0
        0xFFFFFFFFFFFFFFFF,    # data offset: none for fixed disks
        ts,
        b"fery",               # creator application
        0x00010000,            # creator version
        b"Wi2k",               # creator host OS
        size_bytes,            # original size
        size_bytes,            # current size
        c, h, s,               # geometry
        2,                     # disk type: fixed
    )
    body = head + b"\0\0\0\0" + (uid or uuid.uuid4().bytes) + b"\0"
    body += b"\0" * (512 - len(body))
    checksum = (~sum(body)) & 0xFFFFFFFF
    return body[:64] + struct.pack(">I", checksum) + body[68:]


def verify_footer(data: bytes) -> bool:
    if len(data) != 512 or data[:8] != b"conectix":
        return False
    stored = struct.unpack(">I", data[64:68])[0]
    zeroed = data[:64] + b"\0\0\0\0" + data[68:]
    return stored == ((~sum(zeroed)) & 0xFFFFFFFF)
