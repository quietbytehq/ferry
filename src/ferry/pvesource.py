"""Proxmox as a migration source: read a VM, prove the guest can boot elsewhere, and stream its disks.

Read-only against Proxmox with two exceptions, both part of a migration the user confirmed: the clean shutdown of
the source VM, and activating (then deactivating) its volumes on the node so they can be read. The VM's
configuration and its disks are never changed, and nothing is deleted: the VM stays on Proxmox as the way back.
Containers are not VMs and are not offered.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from contextlib import contextmanager

from . import nbd
from .models import Disk, Firmware, Nic, OSFamily, VMSpec
from .preflight import FAIL, OK, WARN, Check

DISK_KEY = re.compile(r"(ide|sata|scsi|virtio)(\d+)")
# storage types whose volumes are a file or a block device on the node, which qemu-nbd can open by path
FILE_TYPES = {"dir", "nfs", "cifs", "glusterfs", "cephfs", "btrfs"}
BLOCK_TYPES = {"lvm", "lvmthin", "zfspool"}
# Proxmox OS types of guests too old for the usual defaults, spelled so the engine's old-guest rules see them
OLD_IDS = {"wxp": "winXP (wxp)", "w2k": "win2000 (w2k)", "w2k3": "winNetStandard (w2k3)", "wvista": "winVista (wvista)",
           "w2k8": "winLonghorn (w2k8)", "l24": "other24xLinux (l24)"}
UNITS = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def size_bytes(text: str) -> int:
    """'32G' -> bytes. 0 when the config gives no size."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)", str(text or "").strip())
    return int(float(m.group(1)) * UNITS.get(m.group(2), 1)) if m else 0


def _opts(value: str) -> tuple[str, dict]:
    parts = str(value).split(",")
    return parts[0], dict(p.partition("=")[::2] for p in parts[1:])


def boot_slot(cfg: dict, slots: list[str]) -> str | None:
    """The disk Proxmox boots from: the first disk in 'boot: order=…', else the old 'bootdisk', else None."""
    m = re.search(r"order=([^,]+)", str(cfg.get("boot", "")))
    for dev in (m.group(1).split(";") if m else []):
        if dev in slots:
            return dev
    return cfg.get("bootdisk") if cfg.get("bootdisk") in slots else None


def spec_from_config(node: str, vmid: int, status: str, cfg: dict) -> VMSpec:
    """A Proxmox VM as Ferry's neutral VM description. Pure: sizes come from the config here; get_vm() replaces
    them with the storage's exact byte counts."""
    ostype = str(cfg.get("ostype", "other"))
    family = OSFamily.WINDOWS if ostype.startswith("w") else OSFamily.LINUX if ostype in ("l24", "l26") else OSFamily.OTHER
    sockets, cores = int(cfg.get("sockets", 1) or 1), int(cfg.get("cores", 1) or 1)
    mem = str(cfg.get("memory", "512"))
    mem = re.search(r"current=(\d+)", mem).group(1) if "current=" in mem else mem
    warnings, notes, disks = [], [], []
    if cfg.get("template"):
        warnings.append("this is a template, not a VM: clone it to a VM first")
    if cfg.get("lock"):
        warnings.append(f"the VM is locked on Proxmox ({cfg['lock']}): wait for that task to finish")
    for key in sorted(cfg, key=lambda k: (DISK_KEY.fullmatch(k).group(1), int(DISK_KEY.fullmatch(k).group(2)))
                      if DISK_KEY.fullmatch(k) else ("~", 0)):
        if not DISK_KEY.fullmatch(key):
            continue
        vol, kv = _opts(cfg[key])
        if kv.get("media") == "cdrom" or vol in ("none", ""):
            continue
        if vol.startswith("/"):
            warnings.append(f"{key} is a disk passed through from the node ({vol}): Ferry copies only disks that live "
                            "on a Proxmox storage")
            continue
        storage = vol.partition(":")[0]
        disks.append(Disk(label=key, capacity_bytes=size_bytes(kv.get("size", "")), used_bytes=None, source_path=vol,
                          controller=DISK_KEY.fullmatch(key).group(1),
                          extra={"slot": key, "volid": vol, "storage": storage, "node": node, "vmid": vmid}))
    first = boot_slot(cfg, [d.label for d in disks])
    if first:
        disks.sort(key=lambda d: d.label != first)          # the boot disk goes first; the rest keep their order
    nics = []
    for key in sorted((k for k in cfg if re.fullmatch(r"net\d+", k)), key=lambda k: int(k[3:])):
        head, kv = _opts(cfg[key])
        model, _, mac = head.partition("=")
        nics.append(Nic(label=key, mac=mac.lower(), network=kv.get("bridge", ""), model=model))
    unused = [k for k in cfg if re.fullmatch(r"unused\d+", k)]
    if unused:
        notes.append(f"{len(unused)} unused disk(s) ({', '.join(sorted(unused))}) are not attached to the VM and are not copied")
    if cfg.get("tpmstate0"):
        notes.append("the VM has a virtual TPM. It does not move: suspend BitLocker inside Windows before the "
                     "migration, and add a TPM to the new VM yourself if Windows 11 needs one")
    passed = sorted(k for k in cfg if re.fullmatch(r"(hostpci|usb)\d+", k) and "spice" not in str(cfg[k]))
    if passed:
        notes.append(f"devices passed through from the node ({', '.join(passed)}) are not carried over")
    return VMSpec(
        name=str(cfg.get("name") or vmid), platform="proxmox", cpus=sockets * cores, cores_per_socket=cores,
        memory_mb=int(float(mem)), firmware=Firmware.UEFI if cfg.get("bios") == "ovmf" else Firmware.BIOS,
        os_family=family, guest_id=OLD_IDS.get(ostype, ostype), power_state="on" if status == "running" else "off",
        has_snapshots=False, disks=disks, nics=nics, warnings=warnings, ident=f"{node}/{vmid}", notes=notes)


def list_vms(c) -> list[VMSpec]:
    """Every QEMU VM on the cluster's online nodes. Containers are left out."""
    vms, _ = c.audit_data()
    out = [spec_from_config(v["node"], v["vmid"], v["status"], v["cfg"]) for v in vms]
    return sorted(out, key=lambda s: s.name.lower())


def get_vm(c, name: str) -> VMSpec:
    """One VM by name, fresh, with exact disk sizes and formats from the storage and its snapshot count.
    Points the connector at the VM's node."""
    same = [s for s in list_vms(c) if s.name == name]
    if not same:
        raise LookupError(f"VM '{name}' not found on {c.ep.name}")
    if len(same) > 1:
        raise LookupError(f"{len(same)} VMs on {c.ep.name} are called '{name}' ({', '.join(s.ident for s in same)}): "
                          "rename one in Proxmox first")
    spec = same[0]
    node, vmid = spec.ident.split("/")
    c.set_node(node)
    kinds: dict[str, str] = {}
    listed: dict[str, dict] = {}
    for d in spec.disks:
        st = d.extra["storage"]
        if st not in kinds:
            kinds[st] = c.storage_kind(st)
            try:
                for item in c.api.nodes(node).storage(st).content.get(vmid=int(vmid)):
                    listed[str(item.get("volid"))] = item
            except Exception:  # noqa: BLE001  (a storage that can't be listed shows up as a failed check below)
                pass
        kind = kinds[st]
        item = listed.get(d.extra["volid"], {})
        d.extra["storage_type"] = kind
        if item.get("size"):
            d.capacity_bytes = int(item["size"])
        if item.get("used") is not None and kind in FILE_TYPES:
            d.used_bytes = int(item["used"])
        d.extra["format"] = str(item.get("format") or _format_of(d.extra["volid"], kind))
        d.thin = kind in ("lvmthin", "zfspool") or d.extra["format"] == "qcow2"
        if kind not in FILE_TYPES | BLOCK_TYPES:
            spec.warnings.append(f"{d.label} is on storage '{st}' of type {kind or 'unknown'}: Ferry reads disks from "
                                 "directory, NFS, CIFS, LVM, LVM-thin and ZFS storages for now")
        elif d.extra["format"] not in ("raw", "qcow2", "vmdk"):
            spec.warnings.append(f"{d.label} has the format {d.extra['format']}, which Ferry can't read")
        elif not d.capacity_bytes:
            spec.warnings.append(f"{d.label}: Proxmox reports no size for {d.extra['volid']}")
    try:
        snaps = [s for s in c.api.nodes(node).qemu(int(vmid)).snapshot.get() if s.get("name") != "current"]
    except Exception:  # noqa: BLE001
        snaps = []
    if snaps:
        spec.notes.append(f"{len(snaps)} snapshot(s) stay on Proxmox: only the VM's current state is copied")
    return spec


def _format_of(volid: str, kind: str) -> str:
    name = volid.partition(":")[2].rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return ext if (kind in FILE_TYPES and ext in ("qcow2", "raw", "vmdk")) else "raw"


def vmid_of(spec: VMSpec) -> tuple[str, int]:
    node, _, vmid = spec.ident.partition("/")
    return node, int(vmid)


def shutdown(c, spec: VMSpec) -> None:
    node, vmid = vmid_of(spec)
    c.set_node(node)
    c.shutdown(vmid)


# ------------------------------------------------------------------ the guest: can it boot on the target?
# Windows: the start values of the drivers Hyper-V needs at boot. Read-only.
HV_PROBE_PS = r"""
$ProgressPreference = 'SilentlyContinue'
$o = foreach ($s in 'vmbus','storvsc','intelide','atapi') {
  $k = "HKLM:\SYSTEM\CurrentControlSet\Services\$s"
  $st = (Get-ItemProperty -Path $k -ErrorAction SilentlyContinue).Start
  $ov = (Get-ItemProperty -Path "$k\StartOverride" -ErrorAction SilentlyContinue).'0'
  "$s=$st/$ov"
}
'FERRYHV ' + ($o -join ' ')
"""

LINUX_MODULES = {"hyperv": ("hv_vmbus", "hv_storvsc")}


def linux_probe_sh(modules: tuple[str, ...]) -> str:
    """Read-only: is each module built into the running kernel or inside its start-up image?"""
    return r"""
k=$(uname -r)
has() {
  if grep -q "/$1\.ko" "/lib/modules/$k/modules.builtin" 2>/dev/null; then echo builtin; return; fi
  for f in "/boot/initramfs-$k.img" "/boot/initrd.img-$k" "/boot/initrd-$k"; do
    [ -r "$f" ] || continue
    if command -v lsinitrd >/dev/null 2>&1; then l=$(lsinitrd "$f" 2>/dev/null)
    elif command -v lsinitramfs >/dev/null 2>&1; then l=$(lsinitramfs "$f" 2>/dev/null)
    else echo unknown; return; fi
    case "$l" in *"/$1.ko"*) echo initramfs; return;; esac
    echo missing; return
  done
  echo unknown
}
tab=$(grep -Ec '^[[:space:]]*/dev/(vd[a-z]|disk/by-id/(virtio|scsi-0QEMU)|disk/by-path/)' /etc/fstab 2>/dev/null)
echo "FERRYMOD kernel=$k """ + " ".join(f"{m}=$(has {m})" for m in modules) + r""" fstab=${tab:-0}"
"""


def parse_hv_probe(out: str, gen: int) -> Check:
    """Windows start-up drivers for Hyper-V. A warning, never a stop: the VM on Proxmox stays as it is, and what
    a healthy Windows shows here has not been confirmed on enough real machines yet."""
    m = re.search(r"FERRYHV (.+)", out or "")
    if not m:
        return Check("Windows start-up drivers for Hyper-V", WARN, "no answer from the check inside Windows")
    vals = dict(p.split("=", 1) for p in m.group(1).split() if "=" in p)

    def boot_start(name: str) -> bool:
        start, _, override = vals.get(name, "/").partition("/")
        return start == "0" and override in ("", "0")

    def show(name: str) -> str:
        start, _, override = vals.get(name, "/").partition("/")
        if not start:
            return f"{name}: not present"
        return f"{name}: start {start}" + (f", override {override}" if override else "")
    need = ("vmbus", "storvsc") if gen == 2 else ("intelide", "atapi")
    missing = [n for n in need if not boot_start(n)]
    seen = "; ".join(show(n) for n in need)
    if not missing:
        return Check("Windows start-up drivers for Hyper-V", OK, f"ready for Generation {gen} ({seen})")
    return Check("Windows start-up drivers for Hyper-V", WARN,
                 f"{', '.join(missing)} is not set to load at start-up ({seen}). Windows may stop with "
                 "INACCESSIBLE_BOOT_DEVICE on Hyper-V. The VM on Proxmox is not changed, so nothing is lost; if the new "
                 "VM doesn't boot, Windows' own start-up repair usually fixes it")


def parse_linux_probe(out: str, modules: tuple[str, ...], target: str) -> list[Check]:
    m = re.search(r"FERRYMOD kernel=(\S+) (.*?) fstab=(\d+)", out or "")
    if not m:
        return [Check(f"Linux start-up image for {target}", WARN, "no answer from the check inside Linux")]
    kernel, fstab = m.group(1), int(m.group(3))
    state = dict(p.split("=", 1) for p in m.group(2).split() if "=" in p)
    out_checks = []
    missing = [x for x in modules if state.get(x) == "missing"]
    unknown = [x for x in modules if state.get(x) not in ("builtin", "initramfs", "missing")]
    fix = (" Inside the VM, as root: on RHEL, CentOS, Rocky, Alma, Fedora or SUSE run  dracut -f --add-drivers "
           f"\"{' '.join(modules)} hv_netvsc\"  On Debian or Ubuntu add those names to /etc/initramfs-tools/modules "
           "and run  update-initramfs -u  Then run the checks again")
    if missing:
        out_checks.append(Check(f"Linux start-up image for {target}", FAIL,
                                f"the start-up image of kernel {kernel} has no {', '.join(missing)}, so Linux could not "
                                f"find its disk on {target}." + fix))
    elif unknown:
        out_checks.append(Check(f"Linux start-up image for {target}", WARN,
                                f"Ferry couldn't read the start-up image of kernel {kernel}, so it can't tell whether "
                                f"Linux will find its disk on {target}." + fix))
    else:
        out_checks.append(Check(f"Linux start-up image for {target}", OK,
                                f"kernel {kernel} has {', '.join(modules)}"))
    if fstab:
        out_checks.append(Check("Disk names in /etc/fstab", FAIL,
                                "/etc/fstab names a disk by its VirtIO name (/dev/vd…, by-id/virtio-… or by-path): on "
                                f"{target} that name is gone. Change those lines to UUID=… (see blkid) first"))
    return out_checks


def guest_checks(c, spec: VMSpec, gen: int) -> list[Check]:
    """Ask the running guest, read-only through the guest agent, whether it can boot on Hyper-V. A VM that is off,
    or has no agent, can't be asked: that is said, not guessed."""
    node, vmid = vmid_of(spec)
    c.set_node(node)
    if spec.os_family not in (OSFamily.WINDOWS, OSFamily.LINUX):
        return []
    title = ("Windows start-up drivers for Hyper-V" if spec.os_family == OSFamily.WINDOWS
             else "Linux start-up image for Hyper-V")
    if spec.power_state != "on":
        return [Check(title, WARN, "not checked: the VM is off, so Ferry can't look inside it. Start it and run the "
                                   "checks again if you want this checked before the copy")]
    if not c.agent_ping(vmid):
        return [Check(title, WARN, "not checked: the QEMU guest agent doesn't answer, so Ferry can't look inside the VM")]
    try:
        if spec.os_family == OSFamily.WINDOWS:
            from .netkeep import ps_command

            return [parse_hv_probe(c.agent_exec(vmid, ps_command(HV_PROBE_PS), timeout=120), gen)]
        mods = LINUX_MODULES["hyperv"]
        return parse_linux_probe(c.agent_exec(vmid, ["/bin/sh", "-c", linux_probe_sh(mods)], timeout=120), mods, "Hyper-V")
    except Exception as e:  # noqa: BLE001
        return [Check(title, WARN, f"not checked: the guest agent would not run Ferry's read-only check ({str(e)[:120]})")]


def capture_network(c, spec: VMSpec) -> list[dict] | None:
    """The static IP settings inside a running Windows guest (read-only), for the report: the network card is a
    new device on the target, so Windows starts it on DHCP. None when they can't be read."""
    if spec.os_family != OSFamily.WINDOWS or spec.power_state != "on":
        return None
    from . import netkeep

    node, vmid = vmid_of(spec)
    c.set_node(node)
    try:
        if not c.agent_ping(vmid):
            return None
        _, out = c.agent_exec(vmid, netkeep.ps_command(netkeep.CAPTURE_PS), timeout=120, with_code=True)
        return netkeep.parse_capture(out)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ the node: tools, and reading a disk
NBD_BASE = "/run"       # where the private socket folder is made on the node


def _spawn(c, command: str):
    """Run `command` on the VM's node with the system ssh client; returns (process, cleanup). Its stdin and stdout
    carry the disk's bytes, so nothing else may write to them."""
    from .paths import ferry_key, popen_kwargs, resolve_key
    from .sshhelper import AskpassEnv, node_ssh_args

    key = resolve_key(c.ep.ssh_key) or (str(ferry_key()) if ferry_key().exists() else None)
    args, passphrase = node_ssh_args(c.ssh_host, c.ep.ssh_user or "root", c.ep.ssh_port, key)
    ap = AskpassEnv(passphrase)
    proc = subprocess.Popen(args + [command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            bufsize=0, env=ap.env(), **popen_kwargs())
    return proc, ap.cleanup


ACTIVATE = "perl -MPVE::Storage -e 'PVE::Storage::activate_volumes(PVE::Storage::config(), [@ARGV])' --"
DEACTIVATE = "perl -MPVE::Storage -e 'PVE::Storage::deactivate_volumes(PVE::Storage::config(), [@ARGV])' --"


def node_checks(c, spec: VMSpec) -> list[Check]:
    """What the source node needs: SSH from this computer, qemu-nbd and socat."""
    from .migrate import _safe

    node, _ = vmid_of(spec)
    c.set_node(node)
    _, err = _safe("SSH to the source node", lambda: c.ssh.run("true"),
                   "edit the Proxmox connection and click 'Set up SSH key'")
    if err:
        return [err]
    missing = [t for t in ("qemu-nbd", "socat") if c.ssh.run(f"command -v {t}", check=False).code != 0]
    return [Check("SSH to the source node", OK, f"{node} ({c.ssh_host})"),
            Check("Tools on the source node", FAIL if missing else OK,
                  f"missing on {node}: {', '.join(missing)} (apt install {' '.join(missing)})" if missing
                  else "qemu-nbd and socat: disks are read through a read-only NBD export")]


class _PipeSock:
    """A child process's stdin/stdout with the two methods the NBD reader needs."""

    def __init__(self, proc):
        self.p = proc

    def sendall(self, data: bytes) -> None:
        self.p.stdin.write(data)

    def recv(self, n: int) -> bytes:
        return self.p.stdout.read(n) or b""

    def close(self) -> None:
        for f in (self.p.stdin, self.p.stdout):
            try:
                f.close()
            except Exception:  # noqa: BLE001
                pass

    def stderr_text(self) -> str:
        try:
            self.p.wait(timeout=20)
        except Exception:  # noqa: BLE001
            self.p.kill()
        try:
            text = self.p.stderr.read().decode(errors="replace")
        except Exception:  # noqa: BLE001
            text = ""
        if "lock" in text.lower():
            text = ("the disk is in use (" + " ".join(text.split())[:160] + "). The VM must be off while its disks are copied, "
                    "and no backup or other task may be reading them")
        return text


@contextmanager
def open_stream(c, disk: Disk):
    """A reader over the disk's content, first byte to last, through qemu-nbd on the VM's node (see nbd.py).
    The system ssh client carries the data, as for the other sources."""
    node, vmid, volid = disk.extra["node"], int(disk.extra["vmid"]), disk.extra["volid"]
    c.set_node(node)
    if c.status(vmid) != "stopped":
        raise RuntimeError(f"VM {vmid} is not off: its disks can only be copied while it is shut down")
    block = disk.extra.get("storage_type") in BLOCK_TYPES
    if block:   # a stopped VM's LVM volumes are switched off: switch them on the way Proxmox itself does
        c.ssh.run(f"{ACTIVATE} {shlex.quote(volid)}", timeout=120)
    proc = cleanup = sock = None
    try:
        path = c.volume_path(volid)
        proc, cleanup = _spawn(c, nbd.serve_command(path, disk.extra.get("format", "raw"), base=NBD_BASE))
        sock = _PipeSock(proc)
        reader = nbd.Reader(sock, describe_failure=sock.stderr_text)
        if reader.size != disk.capacity_bytes:
            raise RuntimeError(f"{disk.label}: the disk is {reader.size} bytes on the node but Proxmox reported "
                               f"{disk.capacity_bytes}; run the checks again")
        yield reader
        reader.close()
    finally:
        if sock:
            sock.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=20)
            except Exception:  # noqa: BLE001
                proc.kill()
                proc.wait()
        if cleanup:
            cleanup()
        if block:
            try:    # back to how a stopped VM's volumes are; never while the VM runs
                if c.status(vmid) == "stopped":
                    c.ssh.run(f"{DEACTIVATE} {shlex.quote(volid)}", check=False, timeout=120)
            except Exception:  # noqa: BLE001
                pass
