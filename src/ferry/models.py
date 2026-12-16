"""Platform-neutral description of a virtual machine.

Every connector translates its own inventory into these dataclasses, so the
pre-flight, transfer and verification code never needs to know which
hypervisor a VM came from.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum

GiB = 1024**3


class Firmware(str, Enum):
    BIOS = "bios"
    UEFI = "uefi"


class OSFamily(str, Enum):
    WINDOWS = "windows"
    LINUX = "linux"
    OTHER = "other"


@dataclass
class Disk:
    label: str                 # e.g. "Hard disk 1"
    capacity_bytes: int        # provisioned (virtual) size
    used_bytes: int | None     # actual allocated size on the datastore, if known
    source_path: str           # platform-specific path, e.g. "[datastore1] web01/web01.vmdk"
    thin: bool = False
    controller: str = ""       # e.g. "scsi", "sata", "ide", "nvme"
    extra: dict = field(default_factory=dict)  # connector-specific details (flat file, dsName...)


@dataclass
class Nic:
    label: str
    mac: str
    network: str               # port group / bridge / switch name on the source
    model: str = ""            # e.g. "vmxnet3", "e1000"


@dataclass
class VMSpec:
    name: str
    platform: str              # "vmware" | "proxmox" | "hyperv"
    cpus: int
    cores_per_socket: int
    memory_mb: int
    firmware: Firmware
    os_family: OSFamily
    guest_id: str              # raw guest OS identifier from the source
    power_state: str           # "off" | "on" | "suspended"
    has_snapshots: bool
    disks: list[Disk] = field(default_factory=list)
    nics: list[Nic] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # reasons this VM can't be migrated as it is
    ident: str = ""            # the source's own id for the VM where names aren't unique, e.g. Proxmox "pve4/117"
    notes: list[str] = field(default_factory=list)      # things the user should know; they don't stop a migration

    @property
    def total_provisioned(self) -> int:
        return sum(d.capacity_bytes for d in self.disks)

    @property
    def total_used(self) -> int:
        return sum(d.used_bytes if d.used_bytes is not None else d.capacity_bytes for d in self.disks)

    def to_dict(self) -> dict:
        return asdict(self)


def human(n: int | float | None) -> str:
    """Format a byte count for people."""
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < 1024 or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TiB"
