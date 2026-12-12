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

from .events import Cancelled, Events
from .models import Firmware, VMSpec

VIRTIO_ISO_URL = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"
VIRTIO_ISO_MAX = 4 << 30   # a sanity cap for the local download (the ISO is about 900 MB)
VIRTIO_ISO_NAME = "virtio-win.iso"
TEMP_SLOT = "scsi30"
MARKER = "ferry-virtio-temp"
TEMP_SIZE = "1G"


def ferry_temp_disk(cfg: dict) -> str | None:
    """The volume at TEMP_SLOT if, and only if, it is Ferry's own temporary disk: the description marker says Ferry
    put a disk there and the disk is the 1 GiB Ferry creates. Anything else at scsi30 is the user's disk."""
    val = str(cfg.get(TEMP_SLOT, ""))
    if not val or "media=cdrom" in val:
        return None
    if not re.search(rf"(?:^|\n){MARKER}={TEMP_SLOT};", str(cfg.get("description", ""))):
        return None
    opts = dict(o.split("=", 1) for o in val.split(",")[1:] if "=" in o)
    if opts.get("size", "").upper() not in (TEMP_SIZE, "1024M"):
        return None
    return val.split(",")[0]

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
    (r"winnt|win31|windows31|win9[58]|winme|dos", "other"),
]
_MODERN = re.compile("|".join(p for p, t in _OSTYPE_RULES if t in ("win10", "win11")))


def windows_ostype(guest_id: str) -> str:
    g = (guest_id or "").lower()
    for pattern, ostype in _OSTYPE_RULES:
        if re.search(pattern, g):
            return ostype
    return "win10"


def virtio_supported(guest_id: str) -> bool:
    """Current virtio-win drivers cover Windows 10/11 and Server 2016 and newer."""
    # a positive match only: an id Ferry doesn't know (windows_ostype falls back to win10 for those) is not proof
    return bool(_MODERN.search((guest_id or "").lower()))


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
def get_virtio_iso(dst, ev: Events, iso_storage: str | None = None) -> str:
    """The virtio-win ISO: one already on any ISO storage; else downloaded on this computer and uploaded through the
    API (the node needs no internet); else downloaded by the node itself. Checked against first use."""
    iso = dst.find_iso_anywhere("virtio-win")
    if iso:
        ev.log(f"Using {iso}", "ok")
        check_iso(dst, iso, ev)
        return iso
    store = iso_storage or dst.iso_storages()[0]
    try:
        import tempfile

        import requests

        ev.stage("Downloading virtio-win.iso on this computer (about 900 MB, one time)")
        with tempfile.TemporaryDirectory() as tmp:
            path = f"{tmp}/{VIRTIO_ISO_NAME}"
            with requests.get(VIRTIO_ISO_URL, stream=True, timeout=60) as r:
                r.raise_for_status()
                total, done = int(r.headers.get("content-length", 0)), 0
                if total > VIRTIO_ISO_MAX:
                    raise RuntimeError(f"the server offers {total} bytes, more than a virtio-win ISO can be")
                with open(path, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        ev.check_cancel()
                        f.write(chunk)
                        done += len(chunk)
                        if done > VIRTIO_ISO_MAX:
                            raise RuntimeError("the download is larger than a virtio-win ISO can be")
                        ev.progress("virtio-win.iso", done, total or done)
            ev.stage(f"Uploading virtio-win.iso to {store}")
            dst.wait_task(dst.upload_iso(store, path, VIRTIO_ISO_NAME), timeout=3600, ev=ev)
    except Cancelled:
        raise                                         # Cancel means stop, not "try the node instead" (audit M4)
    except Exception as e:  # noqa: BLE001
        ev.log(f"Download on this computer failed ({str(e)[:160]}); asking {dst.node} to download it", "warn")
        ev.stage(f"Downloading virtio-win.iso to {store} on {dst.node} (one time)")
        dst.wait_task(dst.download_iso(store, VIRTIO_ISO_URL, VIRTIO_ISO_NAME), timeout=3600, ev=ev)
    iso = f"{store}:iso/{VIRTIO_ISO_NAME}"
    check_iso(dst, iso, ev)
    return iso


def free_cd_slot(cfg: dict) -> str | None:
    """A CD drive to put the ISO in: an existing IDE/SATA CD drive, else a free IDE slot (Windows has drivers)."""
    for k in ("ide2", "ide3", "ide0", "ide1", "sata5", "sata4"):   # sata CD slots are ejected by plan_switch too
        if k in cfg and "media=cdrom" in str(cfg[k]):
            return k
    for k in ("ide2", "ide3", "ide0", "ide1"):
        if k not in cfg:
            return k
    return None


def prepare_virtio(dst, vmid: int, storage: str | None, prof: WinProfile | None, ev: Events) -> str:
    """Attach the virtio-win ISO, a temporary VirtIO SCSI disk (so Windows installs the disk driver on real hardware)
    and turn the guest agent on. Works on any VM. Returns the ISO volume id."""
    iso = get_virtio_iso(dst, ev, prof.iso_storage if prof else None)
    cfg = dst.config(vmid)
    cd_slot = free_cd_slot(cfg)
    if not cd_slot:
        raise RuntimeError("No free CD drive slot (ide0-ide3 are all disks): add a CD drive in Proxmox first")
    if not storage:  # the storage of the VM's first disk
        from .audit import disks

        ds = disks(cfg)
        storage = ds[0][1].split(":")[0] if ds else None
    changes = {cd_slot: f"{iso},media=cdrom"}
    other_scsi = [k for k in cfg if re.fullmatch(r"scsi\d+", k) and k != TEMP_SLOT and "media=cdrom" not in str(cfg[k])]
    hw = str(cfg.get("scsihw", "lsi"))
    if storage and TEMP_SLOT not in cfg and (hw.startswith("virtio-scsi") or not other_scsi):
        new_hw = "virtio-scsi-single" if not hw.startswith("virtio-scsi") else hw
        # Proxmox accepts iothread only with the single-queue controller
        changes[TEMP_SLOT] = f"{storage}:1" + (",iothread=1" if new_hw == "virtio-scsi-single" else "")
        changes["scsihw"] = new_hw
    elif TEMP_SLOT in cfg and not ferry_temp_disk(cfg):
        ev.log(f"{TEMP_SLOT} already holds a disk that isn't Ferry's, so no temporary disk is added; "
               "virtio-win-guest-tools.exe still installs the drivers", "warn")
    elif other_scsi and not hw.startswith("virtio-scsi"):
        ev.log("Disks already use the emulated SCSI controller, so no temporary disk is added; "
               "virtio-win-guest-tools.exe still installs the drivers", "warn")
    agent = str(cfg.get("agent", "0") or "0")
    if not (agent.startswith("1") or "enabled=1" in agent):
        changes["agent"] = "enabled=1"
    desc = re.sub(rf"\n?{MARKER}=\S*", "", str(cfg.get("description", "")))
    # claim the slot only for a disk Ferry created now, or one an earlier run already proved to be Ferry's
    ours = TEMP_SLOT in changes or bool(ferry_temp_disk(cfg))
    changes["description"] = (desc + f"\n{MARKER}={TEMP_SLOT if ours else ''};cd={cd_slot}").strip()
    dst.set_config(vmid, **changes)
    for k, v in changes.items():
        if k != "description":
            ev.log(f"{k}: {v}")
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
# Read-only. A driver package in the store is not enough for the boot disk: Windows makes vioscsi a boot-start
# service (Start=0) only after it has seen a VirtIO SCSI disk. Without that, Windows can't boot from the new disk.
DRIVER_CHECK_PS = r"""
$drv = (pnputil.exe /enum-drivers | Out-String).ToLower()
$k = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\vioscsi' -ErrorAction SilentlyContinue
$start = if ($k) { [int]$k.Start } else { -1 }
'FERRYDRV vioscsi_inf=' + $drv.Contains('vioscsi.inf') + ' netkvm_inf=' + $drv.Contains('netkvm.inf') + ' vioscsi_start=' + $start
"""

NOT_ACTIVE = ("The VirtIO SCSI driver is installed but Windows hasn't set it up to start at boot yet: it does that only "
              "after it has seen a VirtIO SCSI disk. Click 'Attach the drivers…' so Ferry adds its small temporary disk; "
              "Windows then sets the driver up by itself within a minute")


def driver_facts(dst, vmid: int) -> dict:
    """What Windows has, read through the guest agent: {"vioscsi": bool, "netkvm": bool, "start": int}."""
    from .netkeep import ps_command

    out = dst.agent_exec(vmid, ps_command(DRIVER_CHECK_PS), timeout=120)
    m = re.search(r"FERRYDRV vioscsi_inf=(\w+) netkvm_inf=(\w+) vioscsi_start=(-?\d+)", out or "")
    if not m:
        raise RuntimeError("no answer from the driver check inside Windows")
    return {"vioscsi": m.group(1).lower() == "true", "netkvm": m.group(2).lower() == "true", "start": int(m.group(3))}


def drivers_verdict(facts: dict, boot_disk: bool = True, net: bool = True) -> tuple[bool, str]:
    """Proof for the chosen changes only: a network-only change doesn't need the disk driver, and the other way
    round (audit L11)."""
    need = (["vioscsi"] if boot_disk else []) + (["netkvm"] if net else [])
    missing = [d for d in need if not facts.get(d)]
    if missing:
        return False, f"missing driver(s): {', '.join(missing)}"
    if boot_disk and int(facts.get("start", -1)) != 0:
        return False, NOT_ACTIVE
    found = (["vioscsi (boot-start)"] if boot_disk else []) + (["netkvm"] if net else [])
    return True, f"{' and '.join(found)} driver{'s' if len(found) != 1 else ''} present"


def drivers_installed(dst, vmid: int, boot_disk: bool = True, net: bool = True) -> tuple[bool, str]:
    return drivers_verdict(driver_facts(dst, vmid), boot_disk, net)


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


def plan_switch(cfg: dict, cpus: int, disks: bool = True, nics: bool = True) -> tuple[dict, list[str], str | None]:
    """Work out the new config. Returns (changes, keys_to_delete, new_boot)."""
    changes: dict = {"scsihw": "virtio-scsi-single"} if disks else {}
    delete: list[str] = []
    used = {int(k[4:]) for k in cfg if re.fullmatch(r"scsi\d+", k)} | {int(TEMP_SLOT[4:])}   # scsi30 never reused
    renames: dict[str, str] = {}
    for key in sorted(cfg):
        if not disks or not re.fullmatch(r"(sata|ide)\d+", key):
            continue
        val = str(cfg[key])
        if "media=cdrom" in val or val.startswith("none"):
            continue
        n = 0
        while n in used:
            n += 1
        if n >= int(TEMP_SLOT[4:]):
            raise ValueError("No free SCSI slot left for this disk (scsi0-scsi29 are taken)")
        used.add(n)
        vol = val.split(",")[0]
        keep = [o for o in val.split(",")[1:] if o.split("=")[0] not in ("discard", "ssd", "iothread")]
        changes[f"scsi{n}"] = ",".join([vol, *keep]) + ",discard=on,ssd=1,iothread=1"
        delete.append(key)
        renames[key] = f"scsi{n}"
    queues = min(max(1, cpus), 8)
    for key in sorted(cfg):
        if not nics or not re.fullmatch(r"net\d+", key):
            continue
        parts = str(cfg[key]).split(",")
        model, _, mac = parts[0].partition("=")
        if model == "virtio":
            continue
        rest = [o for o in parts[1:] if not o.startswith("queues=")]
        changes[key] = ",".join([f"virtio={mac}" if mac else "virtio", *rest, f"queues={queues}"])
    boot = cfg.get("boot", "")
    new_boot = None
    if boot.startswith("order="):
        order = [renames.get(x, x) for x in boot[6:].split(";")]
        new_boot = "order=" + ";".join(order)
        changes["boot"] = new_boot
    m = re.search(rf"{MARKER}=\S*cd=((?:ide|sata)\d)", cfg.get("description", ""))
    if m and m.group(1) in cfg:
        changes[m.group(1)] = "none,media=cdrom"
    return changes, delete, new_boot


def switch_to_virtio(dst, vmid: int, ev: Events, boot_timeout: int = 300, tweaks: bool = True,
                     remove_vmware_tools: bool = False, keep_ip: bool = True) -> str:
    """History page: the switch for a VM Ferry migrated. Same engine as the Optimize page."""
    from .fixer import FixOptions, apply_fixes

    if dst.status(vmid) != "running" or not dst.agent_ping(vmid):
        raise RuntimeError("The VM must be running with the QEMU guest agent responding. Start it, run "
                           "virtio-win-guest-tools.exe from the CD drive inside Windows, then try again.")
    rep = apply_fixes(dst, vmid, FixOptions(fixes={"disks", "nics", "tempdisk"}, tweaks=tweaks,
                                            remove_vmware_tools=remove_vmware_tools, keep_ip=keep_ip,
                                            boot_timeout=boot_timeout), ev)
    done = rep.get("tweaks") or []
    return "Windows booted on VirtIO SCSI and VirtIO network" + (f" ({', '.join(done)})" if done else "")
