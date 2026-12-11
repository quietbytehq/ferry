"""Turn untrusted source metadata (VM names, MACs, guest IDs) into safe destination values.

VM names and MAC addresses come from the source hypervisor (.vmx files, the
vSphere API) and must never reach a path, a Proxmox option string or a
PowerShell command unchecked.
"""

from __future__ import annotations

import re

from .models import OSFamily, VMSpec

MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}([:-][0-9A-Fa-f]{2}){5}$")
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def proxmox_name(name: str) -> str:
    """A valid Proxmox VM name (DNS-style: letters, digits, hyphens, dots between labels)."""
    s = re.sub(r"[^A-Za-z0-9.-]+", "-", name or "")
    labels = [lab.strip("-") for lab in s.split(".")]
    s = ".".join(lab for lab in labels if lab)
    s = re.sub(r"-{2,}", "-", s)[:63].strip("-.")
    return s or "vm"


def hyperv_name(name: str) -> str:
    """A VM name that is also a safe single Windows folder name."""
    s = re.sub(r"[^A-Za-z0-9 ._-]+", "_", name or "")
    s = re.sub(r"\.{2,}", ".", s).strip(" .")[:100]
    if not s or s.upper().split(".")[0] in WIN_RESERVED:
        s = (s or "vm") + "_"
    return s


def final_name(spec_name: str, new_name: str | None, platform: str) -> str:
    raw = new_name or spec_name
    return proxmox_name(raw) if platform == "proxmox" else hyperv_name(raw)


def valid_mac(mac: str | None) -> str | None:
    """Return the MAC in aa:bb:cc:dd:ee:ff form, or None if it is not a plain MAC address."""
    if not mac or not MAC_RE.match(mac.strip()):
        return None
    return mac.strip().replace("-", ":").lower()


def cpu_topology(cpus: int, cores_per_socket: int, keep: bool = False) -> tuple[int, int]:
    """(sockets, cores) that always add up to exactly `cpus`. One socket unless `keep` asks for the source's layout:
    VMware's sockets mean nothing on Proxmox, and several sockets without NUMA only confuse the guest's scheduler."""
    cpus = max(1, int(cpus or 1))
    if not keep:
        return 1, cpus
    cps = max(1, int(cores_per_socket or cpus))
    if cps > cpus or cpus % cps:
        return 1, cpus
    return cpus // cps, cps


def proxmox_ostype(spec: VMSpec) -> str:
    if spec.os_family == OSFamily.WINDOWS:
        from .winopt import windows_ostype

        return windows_ostype(spec.guest_id)
    if spec.os_family == OSFamily.LINUX:
        g = (spec.guest_id or "").lower()
        return "l24" if re.search(r"other24|rhel[23]\b|rhel[23]_|sles8|redhat|mandrake", g) else "l26"
    g = (spec.guest_id or "").lower()
    return "solaris" if "solaris" in g else "other"
