"""Windows performance profile for Proxmox, and the VirtIO switch-over.

Two phases, because a migrated Windows VM has no VirtIO drivers yet:

1. At migration (safe, no drivers needed): correct OS type (enables Hyper-V
   enlightenments and a local-time clock), guest agent, fixed memory
   (ballooning off), discard + SSD emulation so Windows TRIMs, CPU type, start
   at boot, TPM v2.0 for UEFI guests. Disks stay on SATA and the NIC on
   e1000e so the VM boots as-is. Optionally Ferry also attaches the
   virtio-win ISO and a 1 GiB temporary VirtIO SCSI disk, so Windows loads
   the storage driver while the guest tools are installed.

2. "Switch to VirtIO" (after the guest tools are installed): Ferry confirms
   through the guest agent that vioscsi and netkvm are installed, shuts the
   VM down, moves the disks to VirtIO SCSI (iothread, discard, ssd) and the
   NICs to VirtIO with multiqueue, removes the temporary disk and the ISO,
   boots, and waits for the agent. If the VM does not come back, the old
   configuration is restored automatically.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from .events import Events
from .models import Firmware, VMSpec

VIRTIO_ISO_URL = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"
VIRTIO_ISO_NAME = "virtio-win.iso"
TEMP_SLOT = "scsi30"
MARKER = "ferry-virtio-temp"

# VMware guestOS ids (ESX 3.x .vmx values and vSphere API guestIds) -> Proxmox ostype
_OSTYPE_RULES = [
    (r"windows11|windows2019srvnext|windows2022srvnext|windows2025", "win11"),
    (r"windows9|windows2019srv|windows2016", "win10"),
    (r"windows8", "win8"),
    (r"windows7", "win7"),
    (r"winvista", "wvista"),
    (r"winlonghorn|windows2008", "w2k8"),
    (r"winnet|win2003", "w2k3"),
    (r"winxp", "wxp"),
    (r"win2000", "w2k"),
]


def windows_ostype(guest_id: str) -> str:
    g = (guest_id or "").lower()
    for pattern, ostype in _OSTYPE_RULES:
        if re.search(pattern, g):
            return ostype
    return "win10"


def virtio_supported(guest_id: str) -> bool:
    """Current virtio-win drivers cover Windows 10/11 and Server 2016 and newer."""
    return windows_ostype(guest_id) in ("win10", "win11")


@dataclass
class WinProfile:
    enabled: bool = True
    cpu_type: str = "x86-64-v2-AES"   # "host" is fastest but blocks live migration between different CPUs
    onboot: bool = True
    add_tpm: bool = False             # UEFI guests only
    prepare_virtio: bool = True       # attach virtio-win ISO + temp VirtIO disk (supported Windows only)
    iso_storage: str | None = None    # Proxmox storage holding ISOs; None = first that allows ISOs


def vm_params(spec: VMSpec, prof: WinProfile, storage: str) -> dict:
    """Extra `qm create` parameters for a Windows guest."""
    p = {"ostype": windows_ostype(spec.guest_id), "balloon": 0, "agent": "enabled=1", "vga": "std",
         "cpu": prof.cpu_type, "tablet": 1}
    if prof.onboot:
        p["onboot"] = 1
    if prof.add_tpm and spec.firmware == Firmware.UEFI:
        p["tpmstate0"] = f"{storage}:1,version=v2.0"
    return p


def disk_opts(bus: str) -> str:
    """Per-disk options: no host cache (the safe default, said explicitly), TRIM + SSD on every bus, IO thread only
    on VirtIO SCSI."""
    return ",cache=none,discard=on,ssd=1" + (",iothread=1" if bus == "scsi" else "")


def describe(spec: VMSpec, prof: WinProfile, storage: str) -> str:
    bits = [f"OS type {windows_ostype(spec.guest_id)}", "agent on", "ballooning off", "no host cache", "discard + SSD emulation",
            f"CPU {prof.cpu_type}"]
    if prof.onboot:
        bits.append("start at boot")
    if prof.add_tpm and spec.firmware == Firmware.UEFI:
        bits.append("TPM v2.0")
    if prof.prepare_virtio and virtio_supported(spec.guest_id):
        bits.append("virtio-win ISO + temporary VirtIO disk for the drivers")
    return ", ".join(bits)


# --------------------------------------------------------------------------- phase 1 helpers
def prepare_virtio(dst, vmid: int, storage: str, prof: WinProfile, ev: Events) -> str:
    """Attach the virtio-win ISO and a temporary VirtIO SCSI disk. Returns the ISO volume id."""
    iso_store = prof.iso_storage or dst.iso_storages()[0]
    iso = dst.find_iso(iso_store, "virtio-win")
    if not iso:
        ev.stage(f"Downloading virtio-win.iso to {iso_store} on {dst.node} (one time)")
        upid = dst.download_iso(iso_store, VIRTIO_ISO_URL, VIRTIO_ISO_NAME)
        dst.wait_task(upid, timeout=3600, ev=ev)
        iso = f"{iso_store}:iso/{VIRTIO_ISO_NAME}"
    check_iso(dst, iso, ev)
    cfg = dst.config(vmid)
    cd_slot = "ide2" if "ide2" not in cfg else "ide3"
    desc = cfg.get("description", "")
    dst.set_config(vmid, **{cd_slot: f"{iso},media=cdrom", TEMP_SLOT: f"{storage}:1,iothread=1",
                            "scsihw": "virtio-scsi-single",
                            "description": (desc + f"\n{MARKER}={TEMP_SLOT};cd={cd_slot}").strip()})
    return iso


def check_iso(dst, iso: str, ev: Events) -> str:
    """Remember the ISO's SHA-256 the first time it is used and refuse it if it ever changes.

    The drivers are installed as administrator inside Windows, so a swapped ISO must not slip through."""
    import json
    import shlex

    from .paths import config_dir

    path = dst.volume_path(iso)
    digest = dst.ssh.run(f"sha256sum {shlex.quote(path)}", timeout=600).stdout.split()[0]
    store = config_dir() / "trusted_isos.json"
    try:
        known = json.loads(store.read_text())
    except (OSError, ValueError):
        known = {}
    key = f"{dst.ep.host}:{iso}"
    if key in known and known[key] != digest:
        raise RuntimeError(f"{iso} changed since it was first used (SHA-256 now {digest}, was {known[key]}). "
                           "Delete it from the Proxmox ISO storage so Ferry downloads a fresh copy, or check where it came from.")
    if key not in known:
        known[key] = digest
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps(known, indent=2))
        ev.log(f"virtio-win ISO SHA-256 {digest} (recorded; compare it with the one published on fedorapeople.org)", "ok")
    return digest


# --------------------------------------------------------------------------- phase 2: switch
def drivers_installed(dst, vmid: int) -> tuple[bool, str]:
    out = dst.agent_exec(vmid, ["pnputil.exe", "/enum-drivers"], timeout=120)
    low = out.lower()
    have = {d: (f"{d}.inf" in low) for d in ("vioscsi", "netkvm")}
    missing = [d for d, ok in have.items() if not ok]
    return not missing, ("vioscsi and netkvm drivers present" if not missing else f"missing driver(s): {', '.join(missing)}")


HIGH_PERF = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"

# Finds VMware Tools in the uninstall registry and removes it silently. Newer VMware Tools
# packages may refuse to uninstall outside VMware; that is reported, not forced.
REMOVE_VMWARE_TOOLS_PS = r"""
$keys = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
$t = Get-ItemProperty $keys -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -like 'VMware Tools*' } | Select-Object -First 1
if (-not $t) { 'NOTFOUND'; exit 0 }
$p = Start-Process msiexec.exe -ArgumentList "/x $($t.PSChildName) /qn /norestart REBOOT=ReallySuppress" -Wait -PassThru
'EXIT=' + $p.ExitCode
"""


def windows_tweaks(dst, vmid: int, ev: Events, remove_vmware_tools: bool, power: bool = True) -> list[str]:
    """In-guest settings from the performance list, run through the guest agent. Returns a summary."""
    done = []
    steps = [
        ("High performance power plan", ["powercfg.exe", "/setactive", HIGH_PERF]),
        ("Hibernation and fast startup off", ["powercfg.exe", "/h", "off"]),
    ] if power else []
    for label, cmd in steps:
        try:
            code, out = dst.agent_exec(vmid, cmd, timeout=60, with_code=True)
            if code == 0:
                done.append(label)
                ev.log(f"Windows: {label}", "ok")
            else:
                ev.log(f"Windows: {label} failed ({out.strip()[:120]})", "warn")
        except Exception as e:  # noqa: BLE001
            ev.log(f"Windows: {label} failed ({e})", "warn")
    if remove_vmware_tools:
        ev.stage("Removing VMware Tools inside Windows")
        try:
            code, out = dst.agent_exec(vmid, ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                              REMOVE_VMWARE_TOOLS_PS], timeout=900, with_code=True)
            out = out.strip()
            if "NOTFOUND" in out:
                done.append("VMware Tools not installed")
                ev.log("Windows: VMware Tools not found (already removed)", "ok")
            elif re.search(r"EXIT=(0|3010|1641)\b", out):
                done.append("VMware Tools removed")
                ev.log("Windows: VMware Tools uninstalled (finishes on the next reboot)", "ok")
            else:
                ev.log("Windows: VMware Tools could not be uninstalled automatically "
                       f"({out[-120:]}). Newer VMware Tools refuse to uninstall outside VMware; remove it manually.", "warn")
        except Exception as e:  # noqa: BLE001
            ev.log(f"Windows: VMware Tools removal failed ({e})", "warn")
    return done


def plan_switch(cfg: dict, cpus: int) -> tuple[dict, list[str], str | None]:
    """Work out the new config. Returns (changes, keys_to_delete, new_boot)."""
    changes: dict = {"scsihw": "virtio-scsi-single"}
    delete: list[str] = []
    used = {int(k[4:]) for k in cfg if re.fullmatch(r"scsi\d+", k) and k != TEMP_SLOT}
    renames: dict[str, str] = {}
    for key in sorted(cfg):
        if not re.fullmatch(r"(sata|ide)\d+", key):
            continue
        val = str(cfg[key])
        if "media=cdrom" in val or val.startswith("none"):
            continue
        n = 0
        while n in used:
            n += 1
        used.add(n)
        vol = val.split(",")[0]
        keep = [o for o in val.split(",")[1:] if o.split("=")[0] not in ("discard", "ssd", "iothread")]
        changes[f"scsi{n}"] = ",".join([vol, *keep]) + ",discard=on,ssd=1,iothread=1"
        delete.append(key)
        renames[key] = f"scsi{n}"
    queues = min(max(1, cpus), 8)
    for key in sorted(cfg):
        if not re.fullmatch(r"net\d+", key):
            continue
        parts = str(cfg[key]).split(",")
        model, _, mac = parts[0].partition("=")
        if model == "virtio":
            continue
        rest = [o for o in parts[1:] if not o.startswith("queues=")]
        changes[key] = ",".join([f"virtio={mac}" if mac else "virtio", *rest, f"queues={queues}"])
    if TEMP_SLOT in cfg:
        delete.append(TEMP_SLOT)
    boot = cfg.get("boot", "")
    new_boot = None
    if boot.startswith("order="):
        order = [renames.get(x, x) for x in boot[6:].split(";")]
        new_boot = "order=" + ";".join(order)
        changes["boot"] = new_boot
    m = re.search(rf"{MARKER}=\S*cd=(ide\d)", cfg.get("description", ""))
    if m and m.group(1) in cfg:
        changes[m.group(1)] = "none,media=cdrom"
    return changes, delete, new_boot


def switch_to_virtio(dst, vmid: int, ev: Events, boot_timeout: int = 300, tweaks: bool = True,
                     remove_vmware_tools: bool = False) -> str:
    ev.stage("Checking the guest agent and VirtIO drivers inside Windows")
    if dst.status(vmid) != "running" or not dst.agent_ping(vmid):
        raise RuntimeError("The VM must be running with the QEMU guest agent responding. Start it, run "
                           "virtio-win-guest-tools.exe from the CD drive inside Windows, then try again.")
    ok, detail = drivers_installed(dst, vmid)
    if not ok:
        raise RuntimeError(f"{detail}. Run virtio-win-guest-tools.exe from the CD drive inside Windows first.")
    ev.log(detail, "ok")

    tweaked = []
    if tweaks or remove_vmware_tools:
        ev.stage("Applying Windows settings through the guest agent")
        tweaked = windows_tweaks(dst, vmid, ev, remove_vmware_tools, power=tweaks)

    before = dst.config(vmid)
    cpus = int(before.get("cores", 1)) * int(before.get("sockets", 1))
    changes, delete, _ = plan_switch(before, cpus)

    ev.stage("Shutting Windows down cleanly")
    dst.shutdown(vmid, timeout=300)

    ev.stage("Switching disks to VirtIO SCSI and network to VirtIO")
    dst.set_config(vmid, delete=",".join(delete), **changes)
    # the temporary disk became unusedN: remove its volume
    after = dst.config(vmid)
    tmp_unused = [k for k, v in after.items() if k.startswith("unused") and v == str(before.get(TEMP_SLOT, "")).split(",")[0]]
    if tmp_unused:
        dst.set_config(vmid, delete=",".join(tmp_unused))
    for k, v in changes.items():
        if k.startswith(("scsi", "net")):
            ev.log(f"{k}: {v}")

    ev.stage(f"Booting on VirtIO, waiting up to {boot_timeout}s for Windows")
    dst.start(vmid)
    deadline = time.time() + boot_timeout
    while time.time() < deadline:
        if dst.agent_ping(vmid):
            desc = after.get("description", "")
            dst.set_config(vmid, description=re.sub(rf"\n?{MARKER}=\S*", "", desc).strip() + "\nSwitched to VirtIO by Ferry")
            extra = f" ({', '.join(tweaked)})" if tweaked else ""
            return f"Windows booted on VirtIO SCSI and VirtIO network{extra}"
        time.sleep(10)

    ev.stage("Windows did not come back: restoring the previous configuration")
    try:
        dst.stop(vmid)
        time.sleep(5)
        restore = {k: v for k, v in before.items()
                   if re.fullmatch(r"(sata|ide|scsi|net)\d+|scsihw|boot", k) and k != TEMP_SLOT}
        added = [k for k in changes if k not in before and re.fullmatch(r"scsi\d+", k)]
        dst.set_config(vmid, delete=",".join(added) if added else None, **restore)
        dst.start(vmid)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"VirtIO boot failed and restoring also failed: {e}. Check VM {vmid} in Proxmox.") from e
    raise RuntimeError("Windows did not boot on VirtIO within the time limit; the previous SATA/e1000e "
                       "configuration was restored and the VM restarted.")
