"""Plan and run migrations.

Routes
  VMware API (ESXi/vCenter) -> Proxmox : the Proxmox node pulls each flat VMDK over HTTPS (fastest)
  ESX 3.x/4.x over SSH      -> Proxmox : Ferry relays ESX `cat` -> node `dd`, hashing on the fly
  any VMware source         -> Hyper-V : Ferry relays into a .raw over SMB, adds a VHD footer,
                                         Windows converts it to VHDX, Ferry verifies the content
  Proxmox VM                -> Hyper-V : the same relay; the disk is read on the VM's node through a
                                         read-only NBD export (qcow2, raw, VMDK, LVM and ZFS alike)

Every route: pre-flight checks first (nothing is changed until they pass),
then per disk copy -> verify -> import/convert -> verify, then VM creation,
optional boot test, JSON report, and rollback if anything fails.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .events import Cancelled, Events
from .models import OSFamily, VMSpec, human
from .preflight import FAIL, OK, WARN, Check, PreflightResult, SpaceInputs, source_checks, space_checks
from .transfer import SSHFileSink, relay
from .naming import final_name, valid_mac
from .vhd import footer
from .winopt import WinProfile, describe as win_describe, disk_opts, prepare_virtio, virtio_supported, vm_params, windows_ostype

THIN_TYPES = {"lvmthin", "zfspool", "rbd", "dir", "nfs", "cifs"}
# storages whose new volumes read as zeros: Ferry streams raw disks straight into them, no staging copy
STREAM_TYPES = {"lvmthin", "zfspool"}
from .paths import ferry_key, popen_kwargs, reports_dir, resolve_key

REPORT_DIR = reports_dir()
OLD_GUEST = re.compile(r"win(95|98|nt|2000|xp|net|vista|longhorn)|rhel[2-5]\b|rhel[2-5]_|sles(9|10)|other24|redhat|mandrake|turbolinux|suse\b", re.I)


@dataclass
class Options:
    storage: str                      # Proxmox storage id, or Hyper-V volume like "D:"
    bridge: str = "vmbr0"             # Proxmox bridge, or Hyper-V virtual switch
    node: str | None = None           # Proxmox target node (cluster)
    new_name: str | None = None
    disk_bus: str | None = None       # Proxmox: scsi | sata | ide; default by OS
    nic_model: str | None = None      # Proxmox: virtio | e1000 | e1000e | vmxnet3; default by OS
    legacy_nic: bool | None = None    # Hyper-V: None = automatic for old guests
    keep_mac: bool = True
    shutdown: bool = False
    keep_staging: bool = False
    margin: float = 0.10
    use_used_size: bool = False
    checksum: bool = False            # extra hash on the source host itself
    verify_converted: bool = True     # Hyper-V: hash the VHDX content after conversion
    boot_test: bool = False
    boot_timeout: int = 300
    rollback_on_fail: bool = True
    disk_format: str | None = None    # Proxmox file storages: None = qcow2 (snapshots), or "raw" (faster)
    win: WinProfile | None = None     # Windows performance profile (Proxmox)
    keep_partial: bool = True         # if a disk fails, keep the finished disks so the migration can be resumed
    direct_esxi: bool = True          # vCenter source: read disks straight from the ESXi host (vCenter ticket)
    fast_verify: bool = False         # only the checksum taken while copying + size; skip the read-back passes
    limit_mbps: int = 0               # cap the copy at this many MB/s (0 = no limit)
    keep_sockets: bool = False        # Proxmox: keep the source's socket layout (default: one socket, all cores)
    resume: dict | None = None        # set by Resume: {"vmid": <id or Hyper-V folder>, "done": {"0": {...}}}

    def win_on(self, spec: VMSpec) -> bool:
        return spec.os_family == OSFamily.WINDOWS and self.win is not None and self.win.enabled

    def bus_for(self, spec: VMSpec) -> str:
        if self.disk_bus:
            return self.disk_bus
        if OLD_GUEST.search(spec.guest_id or ""):
            # XP/2003 and older have no AHCI driver (STOP 0x7B on SATA); Vista/2008 only boot from SATA
            # if AHCI was enabled before. IDE always works (4 slots, none used by a CD drive here).
            return "ide" if len(spec.disks) <= 4 else "sata"
        return "sata" if spec.os_family == OSFamily.WINDOWS else "scsi"

    def nic_for(self, spec: VMSpec) -> str:
        if self.nic_model:
            return self.nic_model
        if OLD_GUEST.search(spec.guest_id or ""):
            return "e1000"  # Intel PRO/1000 MT: inbox driver on Windows 2000/XP/2003 and old Linux
        return "e1000e" if spec.os_family == OSFamily.WINDOWS else "virtio"


BOOT_FAILED = "boot failed"   # result: migrated and verified, but the boot test failed or was cancelled


def options_to_dict(opt: "Options") -> dict:
    from dataclasses import asdict

    d = asdict(opt)
    d.pop("resume", None)
    return d


def options_from_dict(d: dict) -> "Options":
    d = dict(d)
    w = d.pop("win", None)
    known = set(Options.__dataclass_fields__)
    opt = Options(**{k: v for k, v in d.items() if k in known})
    opt.win = WinProfile(**w) if w else None
    return opt


@dataclass
class DiskResult:
    label: str
    size: int
    volume: str = ""
    downloaded_bytes: int = 0
    size_match: bool | None = None
    checksum_match: bool | None = None      # end-to-end hash: what left the source == what landed
    compare_identical: bool | None = None   # after import/conversion: final disk == copied data
    sha256: str = ""
    seconds: float = 0.0
    index: int = 0
    verified: bool = False
    slot: str = ""                          # Proxmox: where the disk is attached (scsi0, ide0…)
    route: str = ""                         # how the data travelled, e.g. "direct from ESXi 172.16.0.60"


@dataclass
class Report:
    vm: str
    source: str
    destination: str
    started: str
    ferry_version: str = __version__
    vmid: int | str | None = None
    preflight: list[dict] = field(default_factory=list)
    disks: list[DiskResult] = field(default_factory=list)
    boot: str = "not tested"
    result: str = "running"
    error: str = ""
    finished: str = ""
    path: str = ""
    dest_endpoint: str = ""
    node: str = ""
    os_family: str = ""
    guest_id: str = ""
    virtio: str = ""          # "", "prepared" (ISO + temp disk attached), "switched"
    options: dict = field(default_factory=dict)
    resumable: bool = False   # failed, but finished disks were kept: History offers Resume
    source_ident: str = ""    # the source's own id of the VM (Proxmox: "node/vmid")
    network: list = field(default_factory=list)   # static IP settings read inside the guest before the move
    notes: list = field(default_factory=list)     # what the user has to do or know afterwards

    def save(self) -> Path:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = self.started.replace(":", "").replace("-", "")[:15]
        path = REPORT_DIR / f"{stamp}-{re.sub(r'[^A-Za-z0-9._-]', '_', self.vm)}.json"
        self.path = str(path)
        data = {**self.__dict__, "disks": [d.__dict__ for d in self.disks]}
        path.write_text(json.dumps(data, indent=2))
        return path


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe(check_name: str, fn, hint: str = ""):
    """Run a probe; turn an exception into a failed check instead of a crash."""
    from .trust import TrustError

    try:
        return fn(), None
    except TrustError:
        raise  # unknown/changed host key or certificate: the GUI asks the user, then re-runs the checks
    except Exception as e:  # noqa: BLE001
        return None, Check(check_name, FAIL, f"{e}{(' — ' + hint) if hint else ''}"[:400])


def _hash_of(res, what: str) -> str:
    """First word of a sha256sum/md5sum output; a clear error instead of an IndexError if it is empty."""
    words = (res.stdout or "").split()
    if not words or not re.fullmatch(r"[0-9a-fA-F]{32,128}", words[0]):
        raise RuntimeError(f"{what}: no checksum returned ({(res.stderr or res.stdout or 'empty output').strip()[:200]})")
    return words[0].lower()


def _remaining(spec: VMSpec, opt: Options) -> VMSpec:
    """For a resumed run: the same VM with only the disks still to copy (for the space checks)."""
    from dataclasses import replace

    done = (opt.resume or {}).get("done", {})
    return replace(spec, disks=[d for i, d in enumerate(spec.disks) if str(i) not in done]) if done else spec


def overcommit_check(running: int, new: int, threads: int, node: str) -> Check:
    """vCPUs of the running VMs plus the new one, against the node's threads: busy above 1.5x, too much above 3x."""
    total = running + new
    ratio = total / threads if threads else 0
    text = (f"{running} vCPUs running + {new} for this VM = {total} on {threads} threads ({ratio:.1f}×)")
    if ratio > 3:
        return Check(f"vCPU load on {node}", FAIL, text + ": the VMs will wait for CPU time. Pick a quieter node")
    if ratio > 1.5:
        return Check(f"vCPU load on {node}", WARN, text + ": busy, VMs may slow each other down")
    return Check(f"vCPU load on {node}", OK, text)


def cpu_mem_checks(spec: VMSpec, cpus: int, mem_total: int, mem_free: int, where: str) -> list[Check]:
    need = spec.memory_mb * 1024 * 1024
    out = [Check("CPU on destination", OK if spec.cpus <= cpus else FAIL,
                 f"VM has {spec.cpus} vCPU, {where} has {cpus} logical CPUs")]
    if need > mem_total:
        out.append(Check("Memory on destination", FAIL, f"VM needs {human(need)}, {where} only has {human(mem_total)} in total"))
    elif need > mem_free:
        out.append(Check("Memory on destination", WARN, f"VM needs {human(need)}, {where} has {human(mem_free)} free now "
                                                         "(it can be migrated, but free RAM before starting it)"))
    else:
        out.append(Check("Memory on destination", OK, f"VM needs {human(need)}, {where} has {human(mem_free)} free"))
    return out


# ============================================================================ plan
def plan(src, dst, vm_name: str, opt: Options) -> tuple[VMSpec, PreflightResult]:
    spec = src.get_vm(vm_name)
    pf = PreflightResult()
    if src.platform == "proxmox" and spec.ident:
        node, _, vmid = spec.ident.partition("/")
        pf.add(Check("Source VM", OK, f"{spec.name}: VM {vmid} on node {node}. It is not changed or deleted; it stays on "
                                      "Proxmox, switched off, as the way back"))
    pf.add(*source_checks(spec, opt.shutdown))
    if any(d.capacity_bytes % 512 for d in spec.disks):
        pf.add(Check("Disk sizes", FAIL, "a disk size is not a multiple of 512 bytes"))
    bad_macs = [n.mac for n in spec.nics if n.mac and not valid_mac(n.mac)]
    if bad_macs and opt.keep_mac:
        pf.add(Check("MAC addresses", WARN, f"not a valid MAC, a new one will be generated: {', '.join(bad_macs)[:120]}"))
    for note in spec.notes:
        pf.add(Check("Good to know", WARN, note))
    if src.platform == "proxmox":
        if dst.platform != "hyperv":
            pf.add(Check("Destination", FAIL, "a Proxmox VM can be migrated to Hyper-V for now"))
            return spec, pf
        if not _plan_from_proxmox(src, spec, opt, pf):
            return spec, pf
    if dst.platform == "proxmox":
        _plan_proxmox(src, dst, spec, opt, pf)
    elif dst.platform == "hyperv":
        _plan_hyperv(src, dst, spec, opt, pf)
    else:
        pf.add(Check("Destination", FAIL, f"{dst.platform} is not a supported destination yet"))
    return spec, pf


def _plan_proxmox(src, dst, spec: VMSpec, opt: Options, pf: PreflightResult) -> None:
    if opt.node:
        dst.set_node(opt.node)
    (q, err) = _safe("Cluster quorum", dst.cluster_quorate)
    if err:
        pf.add(err)
    else:
        pf.add(Check("Cluster quorum", OK if q[0] else FAIL, q[1] + ("" if q[0] else " — cluster has no quorum, VM creation would fail")))
    nodes = {n["name"]: n for n in dst.nodes()}
    n = nodes.get(dst.node)
    if not n or n["status"] != "online":
        pf.add(Check("Target node online", FAIL, f"node '{dst.node}' is {n['status'] if n else 'not found'}"))
        return
    pf.add(Check("Target node online", OK, f"{dst.node} ({dst.ssh_host})"))
    ns = dst.node_status()
    pf.add(*cpu_mem_checks(spec, ns["cpus"], ns["mem_total"], ns["mem_free"], f"node {dst.node}"))
    running, err = _safe(f"vCPU load on {dst.node}", dst.running_vcpus)
    pf.add(err or overcommit_check(running, spec.cpus, ns["cpus"], dst.node))

    pools = {p.name: p for p in dst.storage()}
    if opt.storage not in pools:
        pf.add(Check("Destination storage", FAIL, f"'{opt.storage}' is not available on {dst.node}; available: {', '.join(pools) or 'none'}"))
        return
    pool = pools[opt.storage]
    st, err = _safe("Destination storage", lambda: dst.storage_status(opt.storage))
    if err:
        pf.add(err)
        return
    if not st.get("active"):
        pf.add(Check("Destination storage", FAIL, f"{pool.name} ({pool.kind}) is not active on {dst.node} — is the NAS reachable/mounted?"))
        return
    fmt = _fmt(dst, opt)
    stream = fmt == "raw" and not opt.keep_staging and pool.kind in STREAM_TYPES
    pf.add(Check("Destination storage", OK, f"{pool.name} ({pool.kind}{', shared' if pool.shared else ''}) active, "
                                            f"{human(int(st.get('avail', pool.free_bytes)))} free; disks stored as {fmt}"
                                            + ("; copied straight into it (no staging copy)" if stream else "")))

    staging_free, err = _safe("SSH to Proxmox node", lambda: dst.ssh.free_bytes(dst.staging_dir),
                              "edit the Proxmox connection and click 'Set up SSH key'")
    if err:
        pf.add(err)
        return
    sd = shlex.quote(dst.staging_dir)
    dst.ssh.run(f"rm -f {sd}/.ferry-curl-* {sd}/.ferry-cert-* {sd}/*.fifo", check=False)  # leftovers from an interrupted run
    stale = dst.ssh.run(f"find {sd} -maxdepth 1 -name '*-disk*.raw' -mmin +720 -printf '%s %f\\n' 2>/dev/null",
                        check=False).stdout.split("\n")
    stale = [ln.split(" ", 1) for ln in stale if ln.strip()]
    if stale:
        total = sum(int(s[0]) for s in stale)
        pf.add(Check("Old staging files", WARN, f"{len(stale)} file(s), {human(total)}, left by an earlier run in "
                                                f"{dst.staging_dir}; if no migration is running: rm {dst.staging_dir}/*-disk*.raw"))
    spath = dst.storage_path(opt.storage)
    same_fs = bool(spath) and dst.ssh.device_of(spath) == dst.ssh.device_of(dst.staging_dir)
    from . import hosthealth

    health = hosthealth.parse(dst.ssh.run(hosthealth.PROBE, check=False, timeout=60).stdout)
    pf.add(*hosthealth.checks(health, dst.node))
    pf.add(*space_checks(_remaining(spec, opt), SpaceInputs(
        target_free=int(st.get("avail", pool.free_bytes)), staging_free=staging_free, same_filesystem=same_fs,
        keep_staging=opt.keep_staging, margin=opt.margin, thin_target=pool.kind in THIN_TYPES, use_used_size=opt.use_used_size,
        no_staging=stream,
    )))
    if src.platform == "vmware" and getattr(src, "is_vcenter", False):
        hosts = sorted({h for d in spec.disks if re.fullmatch(r"[A-Za-z0-9.:-]+", h := str(d.extra.get("host", "")))})
        if opt.direct_esxi and hosts:
            closed = [h for h in hosts
                      if dst.ssh.run(f"timeout 5 bash -c '</dev/tcp/{h}/443'", check=False).code != 0]
            pf.add(Check("Copy route", WARN if closed else OK,
                         f"{dst.node} can't reach ESXi {', '.join(closed)} on port 443: copying through vCenter (slower)"
                         if closed else f"straight from ESXi {', '.join(hosts)} (vCenter ticket), not through vCenter"))
        else:
            pf.add(Check("Copy route", OK, f"through vCenter {src.ep.host}"))
    if opt.fast_verify:
        pf.add(Check("Verification", WARN, "fast: SHA-256 while copying and size only; the stored disk is not read back"))

    name = final_name(spec.name, opt.new_name, "proxmox")
    asked = opt.new_name or spec.name
    note = f" (from '{asked}', adjusted to Proxmox naming rules)" if name != asked else ""
    if opt.resume:
        vmid = int(opt.resume["vmid"])
        ok = any(int(r.get("vmid", -1)) == vmid for r in dst.api.cluster.resources.get(type="vm"))
        pf.add(Check("Resume", OK if ok else FAIL, f"continuing VM {vmid} ({len(opt.resume.get('done', {}))} disk(s) done)"
                     if ok else f"VM {vmid} no longer exists; start a new migration instead"))
    else:
        exists = dst.vm_exists(name)
        pf.add(Check("Name free on destination", FAIL if exists else OK,
                     f"a VM named '{name}' already exists; choose another name" if exists else name + note))

    need_tools = ["qemu-img", "dd", "sha256sum"] + (["curl"] if src.platform == "vmware" else [])
    missing = [t for t in need_tools if dst.ssh.run(f"command -v {t}", check=False).code != 0]
    pf.add(Check("Tools on Proxmox node", FAIL if missing else OK, f"missing: {', '.join(missing)}" if missing else ", ".join(need_tools)))

    if src.platform != "vmware":
        from .sshhelper import AskpassEnv, node_ssh_args

        key = resolve_key(dst.ep.ssh_key) or (str(ferry_key()) if ferry_key().exists() else None)
        args, passphrase = node_ssh_args(dst.ssh_host, dst.ep.ssh_user or "root", dst.ep.ssh_port, key)
        ap = AskpassEnv(passphrase)
        try:
            r = subprocess.run(args + ["true"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               env=ap.env(), timeout=60, **popen_kwargs())
        finally:
            ap.cleanup()
        pf.add(Check("Data path: this computer → node", OK if r.returncode == 0 else FAIL,
                     "key-based SSH works" if r.returncode == 0 else
                     f"key-based SSH to {dst.ssh_host} failed — edit the Proxmox connection and click 'Set up SSH key' "
                     f"({r.stderr.strip()[:120]})"))
    if opt.checksum and src.platform == "vmware" and not src.ep.ssh_user:
        pf.add(Check("Source checksum", FAIL, "set an SSH user on the VMware connection and enable SSH on ESXi"))

    bus, nic = opt.bus_for(spec), opt.nic_for(spec)
    pf.add(Check("Hardware mapping", OK, f"{spec.firmware.value.upper()}, disks on {bus}, NICs {nic} on {opt.bridge}"
                 + (", MACs kept" if opt.keep_mac else ", new MACs")))
    if spec.os_family == OSFamily.WINDOWS and (bus == "scsi" or nic == "virtio"):
        pf.add(Check("Windows drivers", WARN, "VirtIO selected: the guest needs VirtIO drivers installed first or it won't boot / have network"))
    limit = {"ide": 4, "sata": 6, "scsi": 30, "virtio": 16}.get(bus, 30)      # scsi30 is kept for Ferry's own use
    if len(spec.disks) > limit:
        better = {"ide": "choose SATA or SCSI", "sata": "choose SCSI"}.get(bus, "this VM has too many disks for Ferry")
        pf.add(Check("Disk slots", FAIL, f"{len(spec.disks)} disks but {bus.upper()} has only {limit} slots: {better}"))
    if len(spec.nics) > 32:
        pf.add(Check("Network cards", FAIL, f"{len(spec.nics)} network cards; Proxmox allows 32"))
    if OLD_GUEST.search(spec.guest_id or ""):
        safe = bus == "ide" and nic == "e1000"
        pf.add(Check("Old guest OS", OK if safe else WARN,
                     f"{spec.guest_id}: IDE disks and e1000 network (drivers built into the guest)" if safe else
                     f"{spec.guest_id}: this old OS may not boot on {bus.upper()} or have a {nic} driver; "
                     "IDE disks and e1000 network are the safe choice"))
    if opt.win_on(spec):
        _plan_windows(dst, spec, opt, pf)


def _plan_from_proxmox(src, spec: VMSpec, opt: Options, pf: PreflightResult) -> bool:
    """Source-side checks for a Proxmox VM (all read-only). False when the node can't be reached at all."""
    from . import pvesource

    if not spec.ident:
        return True
    checks = pvesource.node_checks(src, spec)
    pf.add(*checks)
    if any(c.status == FAIL for c in checks):
        return False
    gen = hv_layout(spec, opt)[0]
    pf.add(*pvesource.guest_checks(src, spec, gen))
    if spec.os_family == OSFamily.WINDOWS and spec.nics:
        pf.add(Check("Network settings inside Windows", WARN,
                     "the network card is a new device on Hyper-V, so Windows starts it on DHCP. Ferry reads the static "
                     "IP settings before the shutdown and lists them in the result for you to enter again"
                     if spec.power_state == "on" else
                     "the network card is a new device on Hyper-V, so Windows starts it on DHCP. The VM is off, so Ferry "
                     "can't read its static IP settings: note them yourself before you migrate"))
    elif spec.os_family == OSFamily.LINUX and spec.nics:
        pf.add(Check("Network settings inside Linux", WARN,
                     "the network card gets a new name on Hyper-V (usually eth0). If the network setup names the old "
                     "card (ens18, enp6s18), change it on the VM's console after the first start"))
    return True


def _fmt(dst, opt: Options) -> str:
    auto = dst.disk_format(opt.storage)
    return "raw" if (auto == "qcow2" and opt.disk_format == "raw") else auto


def _plan_windows(dst, spec: VMSpec, opt: Options, pf: PreflightResult) -> None:
    w = opt.win
    pf.add(Check("Windows performance profile", OK, win_describe(spec, w, opt.storage)))
    if w.cpu_type == "host":
        nodes = dst.nodes()
        pf.add(Check("CPU type 'host'", WARN if len(nodes) > 1 else OK,
                     "fastest, but live migration only works between nodes with the same CPU model" if len(nodes) > 1 else "fastest"))
    if w.add_tpm and spec.firmware.value != "uefi":
        pf.add(Check("TPM", WARN, "skipped: TPM needs a UEFI VM, this one boots with BIOS"))
    if not w.prepare_virtio:
        return
    if not virtio_supported(spec.guest_id):
        pf.add(Check("VirtIO drivers", WARN, f"not offered for {windows_ostype(spec.guest_id)}: current virtio-win supports Windows 10/11 "
                                             "and Server 2016+; the VM stays on SATA and e1000e"))
        return
    stores, err = _safe("ISO storage", dst.iso_storages)
    if err:
        pf.add(err)
        return
    store = w.iso_storage or stores[0]
    iso = dst.find_iso(store, "virtio-win")
    pf.add(Check("VirtIO drivers", OK, f"{iso} will be attached with a temporary VirtIO disk; after migration, install the guest "
                                       "tools in Windows, then use 'Switch to VirtIO' on the History page" if iso else
                                       f"virtio-win.iso (~700 MB) will be downloaded to '{store}' on {dst.node} (the node needs internet), "
                                       "then attached with a temporary VirtIO disk"))


def hv_layout(spec: VMSpec, opt: Options) -> tuple[int, bool, list[tuple[str, int, int]]]:
    """Generation, legacy NIC, and (controller, number, location) per disk."""
    gen = 2 if spec.firmware.value == "uefi" else 1
    old = bool(OLD_GUEST.search(spec.guest_id or ""))
    legacy = opt.legacy_nic if opt.legacy_nic is not None else (gen == 1 and old)
    if gen == 2:
        slots = [("SCSI", 0, i) for i in range(len(spec.disks))]
    else:
        ide = [("IDE", 0, 0), ("IDE", 0, 1), ("IDE", 1, 1)]
        slots = [ide[i] if i < 3 else ("SCSI", 0, i - 3) for i in range(len(spec.disks))]
    return gen, legacy, slots


def _plan_hyperv(src, dst, spec: VMSpec, opt: Options, pf: PreflightResult) -> None:
    info, err = _safe("Hyper-V host", dst.host_info, "is the Hyper-V role installed and PowerShell remoting enabled?")
    if err:
        pf.add(err)
        return
    pf.add(Check("Hyper-V host", OK, f"{info.get('Caption', '')} (build {info.get('Build')})"))
    pf.add(*cpu_mem_checks(spec, int(info["LPs"]), int(info["MemTotal"]), int(info["MemFree"]), "the host"))

    gen, legacy, slots = hv_layout(spec, opt)
    if gen == 2 and int(info.get("Build") or 0) < 9600:
        pf.add(Check("VM generation", FAIL, "the VM uses UEFI (needs Generation 2), which needs Windows Server 2012 R2 or newer"))
    else:
        pf.add(Check("VM generation", OK, f"Generation {gen} ({'UEFI' if gen == 2 else 'BIOS'})"))

    switches = info.get("Switches") or []
    pf.add(Check("Virtual switch", OK if opt.bridge in switches else FAIL,
                 opt.bridge if opt.bridge in switches else f"'{opt.bridge}' not found; available: {', '.join(switches) or 'none'}"))
    name = final_name(spec.name, opt.new_name, "hyperv")
    asked = opt.new_name or spec.name
    taken = name in (info.get("VMs") or []) and not opt.resume
    if name != asked:
        pf.add(Check("VM name", OK, f"'{asked}' will be created as '{name}' (safe as a Windows folder name)"))
    if gen == 2 and legacy:
        pf.add(Check("Network adapter", FAIL, "a legacy network adapter can't be used on a Generation 2 (UEFI) VM; "
                                              "choose Automatic or Synthetic"))
    pf.add(Check("Name free on destination", FAIL if taken else OK, f"a VM named '{name}' already exists; choose another name" if taken else name))

    vols = {p.name.upper(): p for p in dst.storage()}
    vol = vols.get(opt.storage.upper()[:2])
    if not vol:
        pf.add(Check("Destination volume", FAIL, f"'{opt.storage}' not found; available: {', '.join(vols) or 'none'}"))
        return
    m = 1 + opt.margin
    rest = _remaining(spec, opt)
    sizes = [d.capacity_bytes for d in rest.disks]
    final = [d.used_bytes if (opt.use_used_size and d.used_bytes) else d.capacity_bytes for d in rest.disks]
    # each disk lands as a full-size .vhd first, is converted to a dynamic .vhdx, then the .vhd is deleted
    need = int((sum(final) + max(sizes, default=0)) * m)
    pf.add(Check("Destination volume space", OK if vol.free_bytes >= need else FAIL,
                 f"{vol.name} needs {human(need)} (disks + one temporary full-size copy), free {human(vol.free_bytes)}"))

    root = (opt.resume or {}).get("vmid") or dst.vm_root(vol.name, name)
    busy, err = _safe("VM folder", lambda: dst.dir_has_files(root) and not opt.resume,
                      "SMB to the admin share failed: enable File and Printer Sharing and use an administrator account")
    if err:
        pf.add(err)
        return
    pf.add(Check("VM folder (SMB)", FAIL if busy else OK, f"{root} already exists and is not empty" if busy else f"{root} — reachable over SMB"))

    places = ", ".join(f"{c} {n}:{l}" for c, n, l in slots)
    pf.add(Check("Hardware mapping", OK, f"Gen {gen}, disks on {places}; NICs {'legacy' if legacy else 'synthetic'} on {opt.bridge}"
                 + (", MACs kept" if opt.keep_mac else ", new MACs")))
    if OLD_GUEST.search(spec.guest_id or ""):
        pf.add(Check("Old guest OS", WARN, f"{spec.guest_id} has no Hyper-V integration services: using a legacy network adapter "
                                           "and IDE disks so it can boot and reach the network" if gen == 1 else
                                           f"{spec.guest_id}: needs integration services for Generation 2"))
        if len(spec.disks) > 3 and gen == 1:
            pf.add(Check("Disks beyond IDE", WARN, "more than 3 disks: the extra disks go on SCSI, which old guests can't see "
                                                   "until integration services are installed"))


# ============================================================================ run
def run(src, dst, vm_name: str, opt: Options, ev: Events | None = None) -> Report:
    ev = ev or Events()
    dest_desc = (f"{dst.ep.name}/{opt.node or getattr(dst, 'node', '')}:{opt.storage}" if dst.platform == "proxmox"
                 else f"{dst.ep.name}:{opt.storage}")
    rep = Report(vm=vm_name, source=src.ep.name, destination=dest_desc, started=_now(),
                 dest_endpoint=dst.ep.name, options=options_to_dict(opt))
    ev.stage("Running pre-flight checks")
    try:
        spec, pf = plan(src, dst, vm_name, opt)
    except Exception as e:  # noqa: BLE001
        rep.result, rep.error, rep.finished = "aborted", f"pre-flight could not run: {e}", _now()
        return rep
    rep.preflight = [c.__dict__ for c in pf.checks]
    if not pf.passed:
        rep.result, rep.error, rep.finished = "aborted", "pre-flight checks failed", _now()
        return rep
    we_stopped = False
    rep.source_ident = spec.ident
    try:
        if src.platform == "proxmox":
            from . import pvesource

            saved = pvesource.capture_network(src, spec)
            if saved:
                from . import netkeep

                rep.network = saved
                if netkeep.static_adapters(saved):
                    rep.notes.append("Static IP settings to enter again in the new VM: " + netkeep.describe(saved))
                    ev.log("Static IP settings read inside Windows: " + netkeep.describe(saved), "ok")
        if spec.power_state != "off":
            ev.stage(f"Shutting down {spec.name} on the source")
            if src.platform == "proxmox":
                pvesource.shutdown(src, spec)
            else:
                src.shutdown(spec.name)
            we_stopped = True
        spec.name = final_name(spec.name, opt.new_name, dst.platform)
        if dst.platform == "proxmox":
            _run_proxmox(src, dst, spec, opt, ev, rep)
        else:
            _run_hyperv(src, dst, spec, opt, ev, rep)
        boot = str(rep.boot or "")
        if boot.startswith("failed") or boot.startswith("skipped: cancelled"):
            rep.result = BOOT_FAILED       # disks copied and verified, but the VM was not seen running (audit M5)
            ev.log(f"Migration finished, but the boot test did not pass: {boot}", "warn")
        else:
            rep.result = "success"
            ev.log("Migration finished", "ok")
        if src.platform == "proxmox":
            rep.notes.insert(0, f"The VM on Proxmox ({spec.ident}) is unchanged and switched off. Don't start it while "
                                "the new VM is on the same network: they share a name and MAC address. Delete it only "
                                "when the new VM has proven itself")
            for note in rep.notes:
                ev.log(note, "warn")
    except Exception as exc:  # noqa: BLE001
        cancelled = isinstance(exc, Cancelled)
        rep.result = "cancelled" if cancelled else "failed"
        rep.error = str(exc)
        if we_stopped and src.platform == "proxmox":
            # said plainly, so a VM is never left off without a word (the lesson of VM 115)
            rep.error += (f" | {vm_name} was shut down for the copy and is still off on Proxmox, unchanged: start it "
                          "there if you need it back now. If you do, start a new migration later instead of Resume")
        ev.log(rep.error, "error")
        finished = [d for d in rep.disks if d.verified]
        if rep.vmid is not None and not cancelled and opt.keep_partial and finished:
            rep.resumable = True
            ev.log(f"Kept {len(finished)} finished disk(s). Fix the problem, then use Resume on the History page "
                   "to continue from the failed disk.", "warn")
            _cleanup_failed_disk(dst, rep, opt)
        elif opt.rollback_on_fail and rep.vmid is not None:
            ev.stage("Rolling back: removing the half-built VM")
            try:
                _rollback(dst, spec, opt, rep)
            except Exception as e2:  # noqa: BLE001
                rep.error += f" | rollback failed: {e2}"
    finally:
        rep.finished = _now()
    return rep


def _cleanup_failed_disk(dst, rep, opt):
    """Keep finished disks, remove only the leftovers of the disk that failed."""
    try:
        if dst.platform == "proxmox":
            vmid = int(rep.vmid)
            if not opt.keep_staging:
                dst.ssh.run(f"rm -f {shlex.quote(dst.staging_dir)}/{vmid}-disk*", check=False)
            for d in rep.disks:  # a volume Ferry was streaming into when it failed: detach and free it
                if not d.verified and d.volume and d.slot:
                    sl, vol = shlex.quote(d.slot), shlex.quote(d.volume)
                    dst.ssh.run(f"qm disk unlink {vmid} --idlist {sl} --force 1 2>/dev/null || "
                                f"qm unlink {vmid} --idlist {sl} --force 1 2>/dev/null || pvesm free {vol}", check=False)
        elif dst.platform == "hyperv":
            for d in rep.disks:
                if not d.verified and d.volume:
                    dst.remove_file(d.volume)
                    dst.remove_file(d.volume[:-1])  # .vhd next to the .vhdx
    except Exception:  # noqa: BLE001
        pass


def _rollback(dst, spec, opt, rep):
    if dst.platform == "proxmox":
        vmid = int(rep.vmid)
        if dst.status(vmid) == "running":
            dst.stop(vmid)
            time.sleep(5)
        dst.api.nodes(dst.node).qemu(vmid).delete(purge=1, **{"destroy-unreferenced-disks": 1})
        if not opt.keep_staging:
            dst.ssh.run(f"rm -f {shlex.quote(dst.staging_dir)}/{vmid}-disk*", check=False)
    else:
        dst.remove_vm(spec.name)
        dst.remove_tree(str(rep.vmid))  # for Hyper-V, vmid holds the VM folder Ferry created


def _resumed_disk(i: int, disk, done: dict) -> DiskResult:
    d = done[str(i)]
    return DiskResult(disk.label, disk.capacity_bytes, volume=d.get("volume", ""), downloaded_bytes=disk.capacity_bytes,
                      size_match=True, checksum_match=d.get("checksum_match"), compare_identical=d.get("compare_identical"),
                      sha256=d.get("sha256", ""), index=i, verified=True)


# ---------------------------------------------------------------------------- proxmox
def _curl_config(user: str, password: str) -> str:
    if any(ch in user + password for ch in "\r\n\0"):
        raise ValueError("The user name or password contains a line break, which Ferry can't pass on safely")
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    return f'user = "{esc(user)}:{esc(password)}"\n'


def _host_pin(dst, host: str, thumbprint: str) -> str:
    """The curl --pinnedpubkey value for an ESXi host, after checking its certificate against the SHA-1
    thumbprint vCenter reports for it (vCenter is already trusted, so it vouches for the host)."""
    q = shlex.quote(f"{host}:443")
    tmp = shlex.quote(f"{dst.staging_dir}/.ferry-cert-{int(time.time() * 1000)}")
    r = dst.ssh.run(
        f"umask 077; echo | timeout 20 openssl s_client -connect {q} -cipher 'DEFAULT:@SECLEVEL=0' 2>/dev/null "
        f"| openssl x509 -outform DER > {tmp} && openssl x509 -inform DER -in {tmp} -noout -fingerprint -sha1 && "
        f"openssl x509 -inform DER -in {tmp} -pubkey -noout | openssl pkey -pubin -outform DER "
        f"| openssl dgst -sha256 -binary | base64; rc=$?; rm -f {tmp}; exit $rc", check=False, timeout=60)
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    fp = next((ln.split("=", 1)[1].upper() for ln in lines if "fingerprint=" in ln.lower()), "")
    pin = next((ln for ln in lines if "=" not in ln[:-2] and len(ln) == 44), "")
    if r.code != 0 or not fp or not pin:
        raise RuntimeError(f"could not read the certificate of {host}:443 from the node")
    if not thumbprint:
        raise RuntimeError(f"vCenter reported no certificate thumbprint for {host}, so the host can't be verified")
    if fp != thumbprint.upper():
        raise RuntimeError(f"{host}'s certificate ({fp[:23]}…) is not the one vCenter reports ({thumbprint[:23]}…)")
    return f"sha256//{pin}"


def _node_pull(src, dst, url: str, target: str, size: int, label: str, ev: Events, *, work: str,
               direct: dict | None = None, limit_mbps: int = 0, sparse: bool = True) -> int:
    """VMware API source: the Proxmox node downloads the flat VMDK itself, into a staging file or straight into
    the target volume (a block device). `direct` reads from the ESXi host with a vCenter ticket instead of
    through vCenter. Writes the SHA-256 of the stream to `work`.sha256; returns the number of bytes received.

    The login (or ticket) reaches curl on its standard input over the SSH channel: it is never written to the
    node's disk and never shows in its process list."""
    ssh = dst.ssh
    esc = lambda v: v.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    if direct:
        secret = f'header = "Cookie: {esc(direct["cookie"])}"\n'
        tls = f"-k --pinnedpubkey {shlex.quote(direct['pin'])} "
    else:
        secret = _curl_config(src.ep.user, src.ep.password())
        tls = "--tlsv1.0 --ciphers 'DEFAULT:@SECLEVEL=0' " if src.ep.legacy_tls else ""
        if getattr(src, "spki", None):
            # self-signed: skip the CA check, but only talk to the certificate the user approved
            tls += f"-k --pinnedpubkey {shlex.quote(src.spki)} "
        # no pin (the connection is set to trust CA-signed certificates): curl checks the certificate and host name
        # against the node's CA list, never -k without a pin (audit H3)
    if limit_mbps:
        tls += f"--limit-rate {int(limit_mbps)}M "
    fifo, sumfile, pidf = shlex.quote(work + ".fifo"), shlex.quote(work + ".sha256"), shlex.quote(work + ".pid")
    prog, errf = shlex.quote(work + ".progress"), shlex.quote(work + ".err")
    inner = (f"set -o pipefail; umask 077; echo $$ > {pidf}; rm -f {fifo} {sumfile}; mkfifo {fifo}; "
             f"sha256sum < {fifo} > {sumfile} & h=$!; "
             f"curl -sS --fail {tls}-K - -w '%{{stderr}}FERRYSIZE=%{{size_download}}\\n' {shlex.quote(url)} 2> {errf} "
             f"| tee {fifo} | dd of={shlex.quote(target)} bs=4M iflag=fullblock {'conv=sparse ' if sparse else ''}status=progress 2> {prog}; "
             f"rc=$?; wait $h; rm -f {fifo}; exit $rc")
    try:
        # setsid: its own process group, so Cancel can stop curl, tee, dd and sha256sum together
        chan = ssh.start(f"setsid -w bash -c {shlex.quote(inner)}", stdin_data=secret)
        ev.progress(label, 0, size)
        while not chan.exit_status_ready():
            if ev.is_cancelled():
                ssh.run(f"p=$(cat {pidf} 2>/dev/null); case \"$p\" in ''|*[!0-9]*) ;; *) kill -TERM -- -\"$p\";; esac", check=False)
                chan.close()
                raise Cancelled("Cancelled by user")
            time.sleep(2)
            r = ssh.run(f"tr '\\r' '\\n' < {prog} 2>/dev/null | grep -o '^[0-9]\\+' | tail -1", check=False)
            ev.progress(label, int(r.stdout.strip() or 0), size)
        code = chan.recv_exit_status()
        if code != 0:
            err = ssh.run(f"grep -v FERRYSIZE {errf} 2>/dev/null | tail -2; tr '\\r' '\\n' < {prog} 2>/dev/null "
                          f"| grep -v '^[0-9]' | tail -2", check=False).stdout.strip()
            hint = ""
            if "-k " not in tls and re.search(r"SSL certificate|certificate verify|curl: \(60\)", err):
                hint = (" The Proxmox node doesn't trust this server's certificate. Add the CA to the node "
                        "(/usr/local/share/ca-certificates, then update-ca-certificates), or untick 'trusted CA' on the "
                        "connection so Ferry pins the certificate you approve.")
            raise RuntimeError(f"Download of {label} failed ({code}): {err[-500:] or 'no error text'}{hint}")
        m = re.search(r"FERRYSIZE=(\d+)", ssh.run(f"grep -o 'FERRYSIZE=[0-9]*' {errf} | tail -1", check=False).stdout)
        if not m:
            raise RuntimeError(f"Download of {label}: the node did not report how many bytes it received")
        ev.progress(label, size, size)
        return int(m.group(1))
    finally:
        ssh.run(f"rm -f {fifo} {pidf} {prog} {errf}", check=False)


def _relay_to_node(src, dst, disk, target: str, label: str, ev: Events, sparse: bool = True) -> str:
    key = resolve_key(dst.ep.ssh_key) or (str(ferry_key()) if ferry_key().exists() else None)
    sink = SSHFileSink(dst.ssh_host, dst.ep.ssh_user or "root", target, key, dst.ep.ssh_port, sparse=sparse)
    try:
        with src.open_stream(disk) as stream:
            digest = relay(stream, sink.write, disk.capacity_bytes, label, ev)
        sink.close()
        return digest
    except BaseException:
        sink.abort()
        raise


def _source_checksum_vmware(src, disk) -> tuple[str, str]:
    from .sshrun import SSH

    path = f"/vmfs/volumes/{disk.extra['datastore']}/{disk.extra['flat']}"
    with SSH(src.ep.host, src.ep.ssh_user, src.ep.ssh_port, src.ep.ssh_key, password=None if src.ep.ssh_key else src.ep.password()) as s:
        for tool in ("sha256sum", "md5sum"):
            r = s.run(f"{tool} {shlex.quote(path)}", check=False, timeout=None)
            if r.code == 0:
                return tool, r.stdout.split()[0]
    raise RuntimeError("No sha256sum/md5sum on the ESXi host")


def _run_proxmox(src, dst, spec: VMSpec, opt: Options, ev: Events, rep: Report) -> None:
    if opt.node:
        dst.set_node(opt.node)
    ev.check_cancel()
    rep.dest_endpoint, rep.node = dst.ep.name, dst.node
    rep.os_family, rep.guest_id = spec.os_family.value, spec.guest_id
    win = opt.win_on(spec)
    resume = opt.resume or {}
    done = resume.get("done", {})
    if resume.get("vmid"):
        vmid = int(resume["vmid"])
        dst.config(vmid)  # still there?
        rep.vmid = vmid
        ev.log(f"Resuming VM {vmid}: {len(done)} disk(s) already done", "ok")
    else:
        ev.stage(f"Creating VM {spec.name} on {dst.node}")
        vmid = dst.create_vm_retry(spec, opt.storage, opt.bridge, opt.nic_for(spec), opt.keep_mac,
                                   extra=vm_params(spec, opt.win, opt.storage) if win else None, keep_sockets=opt.keep_sockets)
        rep.vmid = vmid
        ev.log(f"Created VM {vmid} ({spec.name})", "ok")
        if win:
            ev.log(f"Windows profile applied: {win_describe(spec, opt.win, opt.storage)}", "ok")
    fmt = _fmt(dst, opt)
    bus = opt.bus_for(spec)
    stream = fmt == "raw" and not opt.keep_staging and dst.storage_kind(opt.storage) in STREAM_TYPES
    first = None
    for i, disk in enumerate(spec.disks):
        ev.check_cancel()
        if str(i) in done:
            rep.disks.append(_resumed_disk(i, disk, done))
            first = first or f"{bus}{i}"
            continue
        n = f"{disk.label} ({i + 1} of {len(spec.disks)})"
        cap = disk.capacity_bytes
        t0 = time.time()
        dr = DiskResult(disk.label, cap, index=i)
        rep.disks.append(dr)
        work = f"{dst.staging_dir}/{vmid}-disk{i}"
        slot = f"{bus}{i}"
        if stream:
            # straight into a fresh thin volume, attached right away so a rollback removes it with the VM
            ev.stage(f"Creating a {human(cap)} volume for {disk.label} on {opt.storage}")
            dr.volume = dst.alloc_volume(vmid, opt.storage, cap)
            dr.slot = slot
            dst.attach_disk(vmid, slot, dr.volume + (disk_opts(bus) if win else ""))
            target = dst.volume_path(dr.volume)
            qt = shlex.quote(target)
            wait = (f"for i in 1 2 3 4 5 6 7 8 9 10; do test -b {qt} && exit 0; "
                    f"[ $i = 3 ] && lvchange -ay -K {qt} 2>/dev/null; sleep 1; done; exit 1")
            if not target.startswith("/dev/") or dst.ssh.run(wait, check=False, timeout=60).code != 0:
                raise RuntimeError(f"{dr.volume} has no block device on {dst.node} ({target})")
            # skipping zero blocks is only right when the new volume already reads as zeros
            sparse = dst.thin_zeroing(opt.storage)
            if not sparse:
                ev.log(f"{opt.storage}: the thin pool doesn't zero new blocks, so every block is written", "warn")
        else:
            target = work + ".raw"
            sparse = True
        ev.stage(f"Copying {n}" + (f" straight into {opt.storage}" if stream else ""))
        tc = time.time()
        if src.platform == "vmware":
            got, dr.route = _pull_vmware(src, dst, disk, target, work, stream, opt, ev, sparse)
            q = shlex.quote(work + ".sha256")
            words = dst.ssh.run(f"cat {q} 2>/dev/null; rm -f {q}", check=False).stdout.split()
            dr.sha256 = words[0] if words else ""
            if not dr.sha256:
                raise RuntimeError(f"{disk.label}: the node did not record a SHA-256 of the download")
        else:
            dr.route = f"relayed from {src.ep.host} through this computer"
            dr.sha256 = _relay_to_node(src, dst, disk, target, disk.label, ev, sparse)
            got = cap if stream else int(dst.ssh.run(f"stat -c %s {shlex.quote(target)}").stdout.strip())
        ev.log(f"{disk.label}: copied {human(cap)} in {_dur(time.time() - tc)} ({_rate(cap, time.time() - tc)}), {dr.route}")

        dr.downloaded_bytes = got
        dr.size_match = got == cap
        if not dr.size_match:
            raise RuntimeError(f"{disk.label}: got {got} bytes, expected {cap}")

        if opt.checksum and src.platform == "vmware":
            ev.stage(f"Checksumming {n} on the ESXi host")
            tool, src_hash = _source_checksum_vmware(src, disk)
            got_h = dr.sha256 if tool == "sha256sum" else _hash_of(
                dst.ssh.run_cancellable(f"head -c {cap} {shlex.quote(target)} | {tool}", ev), f"{tool} of {disk.label}")
            if src_hash != got_h:
                raise RuntimeError(f"{disk.label}: {tool} mismatch (source {src_hash}, destination {got_h})")
            ev.log(f"{disk.label}: {tool} matches the disk on the ESXi host", "ok")

        ev.check_cancel()
        if stream:
            if opt.fast_verify:
                ev.log(f"{disk.label}: fast verify: SHA-256 taken while copying, size checked; no read-back", "warn")
            else:
                ev.stage(f"Verifying {n}: reading the volume back")
                tv = time.time()
                back = _hash_of(dst.ssh.run_cancellable(f"head -c {cap} {shlex.quote(target)} | sha256sum", ev),
                                f"SHA-256 of {dr.volume}")
                dr.checksum_match = dr.compare_identical = back == dr.sha256
                if not dr.checksum_match:
                    raise RuntimeError(f"{disk.label}: the volume differs from what was received "
                                       f"(received {dr.sha256[:16]}…, volume {back[:16]}…)")
                ev.log(f"{disk.label}: volume matches what was received, SHA-256 ({_dur(time.time() - tv)})", "ok")
        else:
            ev.stage(f"Importing {n} into {opt.storage} as {fmt}" + ("" if opt.fast_verify else ", checksumming the copy alongside"))
            ti = time.time()
            vfile = shlex.quote(work + ".verify")
            dr.volume = dst.import_disk(vmid, target, opt.storage, fmt, ev,
                                        alongside=None if opt.fast_verify else f"sha256sum {shlex.quote(target)} > {vfile}")
            dr.slot = slot
            dst.attach_disk(vmid, slot, dr.volume + (disk_opts(bus) if win else ""))
            ev.log(f"{disk.label}: imported as {dr.volume} in {_dur(time.time() - ti)}, attached as {slot}")
            if opt.fast_verify:
                ev.log(f"{disk.label}: fast verify: SHA-256 taken while copying, size checked; no read-back", "warn")
            else:
                got_h = _hash_of(dst.ssh.run(f"cat {vfile}; rm -f {vfile}", check=False), f"SHA-256 of the copy of {disk.label}")
                dr.checksum_match = got_h == dr.sha256
                if not dr.checksum_match:
                    raise RuntimeError(f"{disk.label}: SHA-256 mismatch (received {dr.sha256[:16]}…, stored {got_h[:16]}…)")
                ev.log(f"{disk.label}: SHA-256 of the stored copy matches what was received", "ok")
                ev.stage(f"Verifying {n} block by block after import")
                tv = time.time()
                vol_path = dst.volume_path(dr.volume)
                cmp = dst.ssh.run_cancellable(f"qemu-img compare -f raw -F {fmt} {shlex.quote(target)} {shlex.quote(vol_path)}",
                                              ev, check=False)
                dr.compare_identical = cmp.code == 0
                if cmp.code != 0:
                    raise RuntimeError(f"{disk.label}: qemu-img compare reported a difference or error: {cmp.stdout or cmp.stderr}")
                ev.log(f"{disk.label}: imported disk is identical to the copy ({_dur(time.time() - tv)})", "ok")
            if not opt.keep_staging:
                dst.ssh.run(f"rm -f {shlex.quote(target)}", check=False)
        first = first or slot
        dr.seconds = round(time.time() - t0, 1)
        dr.verified = True
        ev.log(f"{disk.label}: done in {_dur(dr.seconds)}", "ok")
    if first:
        dst.set_boot(vmid, first)
    if win and opt.win.prepare_virtio and virtio_supported(spec.guest_id) and "scsi30" not in dst.config(vmid):
        ev.stage("Attaching virtio-win drivers and a temporary VirtIO disk")
        iso = prepare_virtio(dst, vmid, opt.storage, opt.win, ev)
        rep.virtio = "prepared"
        ev.log(f"Attached {iso} and a 1 GiB temporary VirtIO disk. In Windows run virtio-win-guest-tools.exe from the CD, "
               "then use 'Switch to VirtIO' on the History page", "ok")
    if opt.boot_test:
        rep.boot = _boot_test_proxmox(dst, vmid, opt.boot_timeout, ev)


def _dur(sec: float) -> str:
    sec = int(round(sec))
    return f"{sec // 60} min {sec % 60:02d} s" if sec >= 60 else f"{sec} s"


def _rate(nbytes: int, sec: float) -> str:
    return f"{nbytes / max(sec, 0.001) / 1e6:.0f} MB/s"


def _pull_vmware(src, dst, disk, target: str, work: str, stream: bool, opt: Options, ev: Events,
                 sparse: bool = True) -> tuple[int, str]:
    """Copy one VMware disk onto the node: straight from the ESXi host when vCenter can issue a ticket and the node
    reaches the host, otherwise through vCenter. Returns (bytes received, route description)."""
    cap, label = disk.capacity_bytes, disk.label
    direct = None
    if opt.direct_esxi and getattr(src, "is_vcenter", False):
        try:
            direct = src.direct_read(disk)
            if direct:
                direct["pin"] = _host_pin(dst, direct["host"], direct["thumbprint"])
        except Exception as e:  # noqa: BLE001
            ev.log(f"{label}: can't read straight from the ESXi host ({str(e)[:160]}); copying through vCenter", "warn")
            direct = None
    if direct:
        ev.log(f"{label}: reading straight from ESXi host {direct['host']} (vCenter ticket, certificate checked)")
        try:
            got = _node_pull(src, dst, direct["url"], target, cap, label, ev, work=work, direct=direct,
                             limit_mbps=opt.limit_mbps, sparse=sparse)
            return got, f"direct from ESXi {direct['host']}"
        except Cancelled:
            raise
        except Exception as e:  # noqa: BLE001
            ev.log(f"{label}: direct read failed ({str(e)[:160]}); copying again through vCenter", "warn")
            if stream:  # a half-written volume: empty it again, or else write every block, zeros included
                sparse = sparse and dst.ssh.run(f"blkdiscard -f {shlex.quote(target)}", check=False, timeout=600).code == 0
    got = _node_pull(src, dst, src.disk_url(disk), target, cap, label, ev, work=work, limit_mbps=opt.limit_mbps, sparse=sparse)
    return got, f"through {'vCenter' if getattr(src, 'is_vcenter', False) else 'ESXi'} {src.ep.host}"


def _boot_test_proxmox(dst, vmid: int, timeout: int, ev: Events) -> str:
    ev.stage(f"Boot test: starting VM {vmid}, waiting up to {timeout}s for the guest agent")
    dst.start(vmid)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ev.is_cancelled():
            return "skipped: cancelled by user (VM left running)"
        if dst.agent_ping(vmid):
            return "passed: guest agent responded"
        time.sleep(10)
    if dst.status(vmid) == "running":
        return "running, but no guest agent reply (install qemu-guest-agent, or check the console)"
    return "failed: VM is not running"


# ---------------------------------------------------------------------------- hyper-v
def _run_hyperv(src, dst, spec: VMSpec, opt: Options, ev: Events, rep: Report) -> None:
    gen, legacy, slots = hv_layout(spec, opt)
    resume = opt.resume or {}
    done = resume.get("done", {})
    rep.dest_endpoint = dst.ep.name
    rep.os_family, rep.guest_id = spec.os_family.value, spec.guest_id
    root = resume.get("vmid") or dst.vm_root(opt.storage, spec.name)
    vdir = ntpath.join(root, "Virtual Hard Disks")
    ev.stage(f"Preparing folder {vdir}")
    dst.makedirs(vdir)
    rep.vmid = root  # rollback removes this folder (it was empty/absent before)
    if done:
        ev.log(f"Resuming in {root}: {len(done)} disk(s) already done", "ok")
    paths = []
    for i, disk in enumerate(spec.disks):
        ev.check_cancel()
        if str(i) in done:
            dr = _resumed_disk(i, disk, done)
            rep.disks.append(dr)
            paths.append(dr.volume)
            continue
        n = f"{disk.label} ({i + 1} of {len(spec.disks)})"
        t0 = time.time()
        dr = DiskResult(disk.label, disk.capacity_bytes, index=i)
        rep.disks.append(dr)
        base = ntpath.join(vdir, f"{spec.name}-disk{i}")
        vhd, vhdx = base + ".vhd", base + ".vhdx"
        dr.volume = vhdx

        ev.stage(f"Copying {n} to the Hyper-V host")
        whole = hashlib.sha256()  # hash of the complete .vhd file (data + footer), for the fallback check
        with src.open_stream(disk) as stream, dst.open_write(vhd, "wb") as out:
            dr.sha256 = relay(stream, out.write, disk.capacity_bytes, disk.label, ev, also=(whole,))
            tail = footer(disk.capacity_bytes)
            out.write(tail)
        whole.update(tail)
        dr.downloaded_bytes = disk.capacity_bytes
        dr.size_match = True
        ev.log(f"{disk.label}: copied ({human(disk.capacity_bytes)}), VHD footer added")

        ev.check_cancel()
        ev.stage(f"Converting {n} to VHDX on the host")
        dst.convert_to_vhdx(vhd, vhdx, ev)

        if opt.verify_converted:
            # one read: the VHDX content checks both the copy and the conversion; the .vhd is the fallback
            ev.stage(f"Verifying {n}: SHA-256 of the VHDX content (read-only mount)")
            try:
                got = dst.vhdx_content_hash(vhdx, disk.capacity_bytes, ev)
                dr.checksum_match = dr.compare_identical = got == dr.sha256
                if not dr.compare_identical:
                    raise RuntimeError(f"{disk.label}: VHDX content differs from what was read from the source")
                ev.log(f"{disk.label}: VHDX content matches the source byte for byte (SHA-256)", "ok")
            except Cancelled:
                raise
            except Exception as e:  # noqa: BLE001
                if dr.compare_identical is False:
                    raise
                ev.log(f"{disk.label}: no read-only mount ({str(e)[:120]}); checking the copied file instead", "warn")
                got = dst.file_hash(vhd, ev)
                dr.checksum_match = got == whole.hexdigest()
                if not dr.checksum_match:
                    raise RuntimeError(f"{disk.label}: the file on the Hyper-V host differs from what was read from the source")
                ev.log(f"{disk.label}: copy on the host matches the source (SHA-256)", "ok")
        dst.remove_file(vhd)
        paths.append(vhdx)
        dr.seconds = round(time.time() - t0, 1)
        dr.verified = True

    ev.check_cancel()
    ev.stage(f"Creating Hyper-V VM {spec.name} (Generation {gen})")
    dst.create_vm(spec.name, root, gen, spec.cpus, spec.memory_mb, spec.os_family)
    for (ctrl, num, loc), p in zip(slots, paths, strict=True):
        dst.attach_disk(spec.name, p, ctrl, num, loc)
    for nic in spec.nics or []:
        dst.add_nic(spec.name, opt.bridge, nic.mac if opt.keep_mac else None, legacy)
    if not spec.nics:
        ev.log("Source VM has no network adapters; none added", "warn")
    if gen == 2:
        dst.set_first_boot_disk(spec.name)
    ev.log(f"VM {spec.name} created: Gen {gen}, {spec.cpus} vCPU, {human(spec.memory_mb * 1024**2)}, "
           f"{len(paths)} disk(s), {len(spec.nics)} {'legacy ' if legacy else ''}NIC(s)", "ok")
    if opt.boot_test:
        rep.boot = _boot_test_hyperv(dst, spec.name, opt.boot_timeout, ev)


def _boot_test_hyperv(dst, name: str, timeout: int, ev: Events) -> str:
    ev.stage(f"Boot test: starting {name}, waiting up to {timeout}s for a heartbeat")
    dst.start(name)
    deadline = time.time() + timeout
    state = hb = ""
    while time.time() < deadline:
        if ev.is_cancelled():
            return "skipped: cancelled by user (VM left running)"
        state, hb = dst.heartbeat(name)
        if hb.lower().startswith("ok"):
            return f"passed: heartbeat {hb}"
        time.sleep(10)
    if state.lower() == "running":
        return "running, but no heartbeat (normal for old guests without integration services — check the console)"
    return f"failed: VM state is {state}"
