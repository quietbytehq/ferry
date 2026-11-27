"""Plan and run a VMware -> Proxmox migration.

Data path: the Proxmox node pulls each flat VMDK straight from ESXi/vCenter
over HTTPS into a staging file, so the machine running Ferry only
orchestrates and needs almost no disk space of its own.

Per disk:  download -> size check -> (optional) end-to-end checksum ->
           qm disk import -> attach -> qemu-img compare -> delete staging file
"""

from __future__ import annotations

import json
import shlex
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .connectors.proxmox import ProxmoxConnector
from .connectors.vmware import VMwareConnector
from .events import Cancelled, Events
from .models import OSFamily, VMSpec, human
from .preflight import FAIL, OK, WARN, Check, PreflightResult, SpaceInputs, source_checks, space_checks

THIN_TYPES = {"lvmthin", "zfspool", "rbd", "dir", "nfs", "cifs"}
REPORT_DIR = Path.home() / ".local" / "share" / "ferry" / "reports"


@dataclass
class Options:
    storage: str
    bridge: str = "vmbr0"
    new_name: str | None = None
    disk_bus: str | None = None       # scsi | sata | ide; default by OS
    nic_model: str | None = None      # virtio | e1000 | e1000e | vmxnet3; default by OS
    keep_mac: bool = True
    shutdown: bool = False
    keep_staging: bool = False
    margin: float = 0.10
    use_used_size: bool = False
    checksum: bool = False            # end-to-end hash (needs SSH to ESXi)
    boot_test: bool = False
    boot_timeout: int = 300
    rollback_on_fail: bool = True

    def bus_for(self, spec: VMSpec) -> str:
        # Windows has no VirtIO drivers out of the box: SATA boots everywhere.
        return self.disk_bus or ("sata" if spec.os_family == OSFamily.WINDOWS else "scsi")

    def nic_for(self, spec: VMSpec) -> str:
        return self.nic_model or ("e1000e" if spec.os_family == OSFamily.WINDOWS else "virtio")


@dataclass
class DiskResult:
    label: str
    size: int
    volume: str = ""
    downloaded_bytes: int = 0
    size_match: bool | None = None
    checksum_match: bool | None = None
    compare_identical: bool | None = None
    seconds: float = 0.0


@dataclass
class Report:
    vm: str
    source: str
    destination: str
    started: str
    ferry_version: str = __version__
    vmid: int | None = None
    preflight: list[dict] = field(default_factory=list)
    disks: list[DiskResult] = field(default_factory=list)
    boot: str = "not tested"
    result: str = "running"
    error: str = ""
    finished: str = ""
    path: str = ""

    def save(self) -> Path:
        REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = self.started.replace(":", "").replace("-", "")[:15]
        path = REPORT_DIR / f"{stamp}-{self.vm}.json"
        self.path = str(path)
        data = {**self.__dict__, "disks": [d.__dict__ for d in self.disks]}
        path.write_text(json.dumps(data, indent=2))
        return path


# --------------------------------------------------------------------------
def plan(src: VMwareConnector, dst: ProxmoxConnector, vm_name: str, opt: Options) -> tuple[VMSpec, PreflightResult]:
    spec = src.get_vm(vm_name)
    pf = PreflightResult()
    pf.add(*source_checks(spec, opt.shutdown))

    # destination storage
    pools = {p.name: p for p in dst.storage()}
    if opt.storage not in pools:
        pf.add(Check("Destination storage exists", FAIL, f"'{opt.storage}' not found; available: {', '.join(pools) or 'none'}"))
        return spec, pf
    pool = pools[opt.storage]
    pf.add(Check("Destination storage exists", OK, f"{pool.name} ({pool.kind}), {human(pool.free_bytes)} free"))

    staging_free = dst.ssh.free_bytes(dst.staging_dir)
    spath = dst.storage_path(opt.storage)
    same_fs = bool(spath) and dst.ssh.device_of(spath) == dst.ssh.device_of(dst.staging_dir)
    pf.add(*space_checks(spec, SpaceInputs(
        target_free=pool.free_bytes,
        staging_free=staging_free,
        same_filesystem=same_fs,
        keep_staging=opt.keep_staging,
        margin=opt.margin,
        thin_target=pool.kind in THIN_TYPES,
        use_used_size=opt.use_used_size,
    )))

    # memory on the node (warning only: VM may not be started right away)
    node = dst.api.nodes(dst.node).status.get()
    free_mem = int(node["memory"]["free"])
    need_mem = spec.memory_mb * 1024 * 1024
    pf.add(Check("Destination node memory", OK if free_mem >= need_mem else WARN,
                 f"VM needs {human(need_mem)}, node has {human(free_mem)} free"))

    name = opt.new_name or spec.name
    pf.add(Check("Name free on destination", FAIL if dst.vm_exists(name) else OK,
                 f"a VM named '{name}' already exists; use --name" if dst.vm_exists(name) else name))

    # tools present on the node
    missing = [t for t in ("curl", "qemu-img", "dd") if dst.ssh.run(f"command -v {t}", check=False).code != 0]
    pf.add(Check("Tools on Proxmox node", FAIL if missing else OK, f"missing: {', '.join(missing)}" if missing else "curl, qemu-img, dd"))

    if opt.checksum and not src.ep.ssh_user:
        pf.add(Check("End-to-end checksum", FAIL, "set ssh_user on the VMware endpoint and enable SSH on ESXi"))

    bus, nic = opt.bus_for(spec), opt.nic_for(spec)
    pf.add(Check("Hardware mapping", OK, f"{spec.firmware.value.upper()}, disks on {bus}, NICs {nic}"
                 + (", MACs kept" if opt.keep_mac else ", new MACs")))
    if spec.os_family == OSFamily.WINDOWS and (bus == "scsi" or nic == "virtio"):
        pf.add(Check("Windows drivers", WARN, "VirtIO selected: the guest needs VirtIO drivers installed first or it won't boot / have network"))
    return spec, pf


# --------------------------------------------------------------------------
def _curl_config(user: str, password: str) -> str:
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    return f'user = "{esc(user)}:{esc(password)}"\n'


def _download(src: VMwareConnector, dst: ProxmoxConnector, url: str, target: str, size: int, label: str, ev: Events) -> None:
    ssh = dst.ssh
    cfg = f"{dst.staging_dir}/.ferry-curl-{int(time.time())}"
    ssh.write_file(cfg, _curl_config(src.ep.user, src.ep.password()))
    tls = "--tlsv1.0 --ciphers 'DEFAULT:@SECLEVEL=0' " if src.ep.legacy_tls else ""
    inner = (
        f"set -o pipefail; curl -sS --fail -k {tls}-K {shlex.quote(cfg)} {shlex.quote(url)} "
        f"| dd of={shlex.quote(target)} bs=4M iflag=fullblock conv=sparse status=none"
    )
    cmd = f"bash -c {shlex.quote(inner)}"
    try:
        chan = ssh.start(cmd)
        ev.progress(label, 0, size)
        while not chan.exit_status_ready():
            if ev.is_cancelled():
                chan.close()
                ssh.run(f"pkill -f {shlex.quote(target)}", check=False)
                raise Cancelled("Cancelled by user")
            time.sleep(2)
            r = ssh.run(f"stat -c %s {shlex.quote(target)} 2>/dev/null || echo 0", check=False)
            ev.progress(label, int(r.stdout.strip() or 0), size)
        code = chan.recv_exit_status()
        out = b""
        while chan.recv_ready():
            out += chan.recv(65536)
        if code != 0:
            raise RuntimeError(f"Download of {label} failed ({code}): {out.decode(errors='replace')[-500:]}")
        ev.progress(label, size, size)
    finally:
        ssh.run(f"rm -f {shlex.quote(cfg)}", check=False)


def _source_checksum(src: VMwareConnector, disk) -> tuple[str, str]:
    """Hash the flat file on the ESXi host itself (busybox has sha256sum on 6.x+, md5sum everywhere)."""
    from .sshrun import SSH

    path = f"/vmfs/volumes/{disk.extra['datastore']}/{disk.extra['flat']}"
    with SSH(src.ep.host, src.ep.ssh_user, src.ep.ssh_port, src.ep.ssh_key, password=None if src.ep.ssh_key else src.ep.password()) as s:
        for tool in ("sha256sum", "md5sum"):
            r = s.run(f"{tool} {shlex.quote(path)}", check=False, timeout=None)
            if r.code == 0:
                return tool, r.stdout.split()[0]
    raise RuntimeError("No sha256sum/md5sum on the ESXi host")


def run(src: VMwareConnector, dst: ProxmoxConnector, vm_name: str, opt: Options, ev: Events | None = None) -> Report:
    ev = ev or Events()
    rep = Report(vm=vm_name, source=src.ep.name, destination=f"{dst.ep.name}/{dst.node}:{opt.storage}",
                 started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    ev.stage("Running pre-flight checks")
    spec, pf = plan(src, dst, vm_name, opt)
    rep.preflight = [c.__dict__ for c in pf.checks]
    if not pf.passed:
        rep.result, rep.error = "aborted", "pre-flight checks failed"
        rep.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rep.save()
        return rep

    vmid = None
    try:
        if spec.power_state != "off":
            ev.stage(f"Shutting down {spec.name} on the source")
            src.shutdown(spec.name)

        vmid = dst.next_vmid()
        rep.vmid = vmid
        if opt.new_name:
            spec.name = opt.new_name
        ev.check_cancel()
        ev.stage(f"Creating VM {vmid} ({spec.name}) on {dst.node}")
        dst.create_vm(vmid, spec, opt.storage, opt.bridge, opt.nic_for(spec), opt.keep_mac)

        bus = opt.bus_for(spec)
        first_slot = None
        for i, disk in enumerate(spec.disks):
            ev.check_cancel()
            n = f"{disk.label} ({i + 1} of {len(spec.disks)})"
            ev.stage(f"Copying {n}")
            t0 = time.time()
            dr = DiskResult(disk.label, disk.capacity_bytes)
            rep.disks.append(dr)
            staged = f"{dst.staging_dir}/{vmid}-disk{i}.raw"

            _download(src, dst, src.disk_url(disk), staged, disk.capacity_bytes, disk.label, ev)
            ev.log(f"{disk.label}: copy finished")

            # check 1: size
            dr.downloaded_bytes = int(dst.ssh.run(f"stat -c %s {shlex.quote(staged)}").stdout.strip())
            dr.size_match = dr.downloaded_bytes == disk.capacity_bytes
            if not dr.size_match:
                raise RuntimeError(f"{disk.label}: got {dr.downloaded_bytes} bytes, expected {disk.capacity_bytes}")

            # check 2 (optional): end-to-end hash, source file vs staged file
            if opt.checksum:
                ev.stage(f"Checksumming {n} on source and destination")
                tool, src_hash = _source_checksum(src, disk)
                dst_hash = dst.ssh.run(f"{tool} {shlex.quote(staged)}", timeout=None).stdout.split()[0]
                dr.checksum_match = src_hash == dst_hash
                if not dr.checksum_match:
                    raise RuntimeError(f"{disk.label}: {tool} mismatch (source {src_hash}, destination {dst_hash})")
                ev.log(f"{disk.label}: {tool} matches source ({src_hash[:16]}…)")

            ev.check_cancel()
            ev.stage(f"Importing {n} into {opt.storage}")
            dr.volume = dst.import_disk(vmid, staged, opt.storage)
            slot = f"{bus}{i}"
            dst.attach_disk(vmid, slot, dr.volume)
            first_slot = first_slot or slot

            # check 3: block-by-block compare of staged copy vs imported volume
            ev.log(f"{disk.label}: imported as {dr.volume}, attached as {slot}")
            ev.stage(f"Verifying {n} block by block")
            target_path = dst.volume_path(dr.volume)
            cmp = dst.ssh.run(f"qemu-img compare -f raw -F raw {shlex.quote(staged)} {shlex.quote(target_path)}",
                              check=False, timeout=None)
            dr.compare_identical = cmp.code == 0
            if cmp.code != 0:
                raise RuntimeError(f"{disk.label}: qemu-img compare reported a difference or error: {cmp.stdout or cmp.stderr}")
            ev.log(f"{disk.label}: verified identical to the source copy", "ok")

            if not opt.keep_staging:
                dst.ssh.run(f"rm -f {shlex.quote(staged)}", check=False)
            dr.seconds = round(time.time() - t0, 1)

        if first_slot:
            dst.set_boot(vmid, first_slot)

        if opt.boot_test:
            rep.boot = _boot_test(dst, vmid, opt.boot_timeout, ev)

        rep.result = "success"
        ev.log("Migration finished", "ok")
    except Exception as exc:  # noqa: BLE001
        rep.result = "cancelled" if isinstance(exc, Cancelled) else "failed"
        rep.error = str(exc)
        ev.log(rep.error, "error")
        if vmid is not None and opt.rollback_on_fail:
            ev.stage(f"Rolling back: removing VM {vmid} from {dst.node}")
            try:
                if dst.status(vmid) == "running":
                    dst.stop(vmid)
                    time.sleep(5)
                dst.api.nodes(dst.node).qemu(vmid).delete(purge=1, **{"destroy-unreferenced-disks": 1})
            except Exception as e2:  # noqa: BLE001
                rep.error += f" | rollback failed: {e2}"
        if vmid is not None and not opt.keep_staging:
            dst.ssh.run(f"rm -f {shlex.quote(dst.staging_dir)}/{vmid}-disk*.raw", check=False)
    finally:
        rep.finished = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return rep


def _boot_test(dst: ProxmoxConnector, vmid: int, timeout: int, ev: Events) -> str:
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
