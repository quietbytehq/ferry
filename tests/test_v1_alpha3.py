"""1.0 alpha 3: Proxmox as a migration source (Proxmox VM -> Hyper-V)."""
import hashlib
import os
import shutil
import socket
import struct
import subprocess
import threading

import pytest

from ferry import migrate, nbd, pvesource
from ferry.config import Endpoint
from ferry.connectors.base import StoragePool
from ferry.connectors.proxmox import ProxmoxConnector
from ferry.events import Events
from ferry.models import Firmware, OSFamily
from ferry.preflight import FAIL, OK, WARN

GiB = 1 << 30
HAVE_QEMU = bool(shutil.which("qemu-nbd") and shutil.which("qemu-img") and shutil.which("socat") and os.name == "posix")
needs_qemu = pytest.mark.skipif(not HAVE_QEMU, reason="qemu-nbd, qemu-img and socat are needed for the real disk read")

WIN = {
    "name": "StdDomain", "ostype": "win11", "sockets": 2, "cores": 4, "memory": "8192", "bios": "ovmf",
    "boot": "order=scsi1;ide2;net0", "scsihw": "virtio-scsi-single",
    "scsi0": "NAS1:117/vm-117-disk-2.qcow2,discard=on,size=40G",
    "scsi1": "NAS1:117/vm-117-disk-1.qcow2,cache=writeback,size=150G,discard=on,iothread=1",
    "ide2": "NAS2-ISO:iso/virtio-win.iso,media=cdrom,size=856810K",
    "efidisk0": "NAS1:117/vm-117-disk-0.qcow2,efitype=4m,size=528K", "tpmstate0": "NAS1:117/vm-117-disk-3.raw,size=4M",
    "net0": "virtio=BC:24:11:5E:6F:70,bridge=vmbr0", "net1": "e1000=BC:24:11:5E:6F:71,bridge=vmbr1,link_down=1",
    "unused0": "NAS1:117/vm-117-disk-9.qcow2", "agent": "enabled=1",
}
LNX = {"name": "koha", "ostype": "l26", "cores": 2, "memory": "current=4096,ballooned=2048",
       "virtio0": "local-lvm:vm-140-disk-0,size=32G", "net0": "virtio=BC:24:11:00:00:40,bridge=vmbr0", "boot": "c",
       "bootdisk": "virtio0"}


# ---------------------------------------------------------------- reading the VM (pure)
def test_a_proxmox_config_becomes_a_neutral_vm():
    s = pvesource.spec_from_config("pve4", 117, "running", WIN)
    assert (s.name, s.ident, s.platform, s.power_state) == ("StdDomain", "pve4/117", "proxmox", "on")
    assert (s.cpus, s.cores_per_socket, s.memory_mb) == (8, 4, 8192)
    assert s.firmware == Firmware.UEFI and s.os_family == OSFamily.WINDOWS and s.guest_id == "win11"
    # the boot disk first, whatever its slot number; the CD, the EFI disk and the TPM state are not data disks
    assert [d.label for d in s.disks] == ["scsi1", "scsi0"]
    assert s.disks[0].capacity_bytes == 150 * GiB and s.disks[0].extra["volid"] == "NAS1:117/vm-117-disk-1.qcow2"
    assert s.disks[0].extra["storage"] == "NAS1" and s.disks[0].controller == "scsi"
    assert [(n.label, n.mac, n.network, n.model) for n in s.nics] == [
        ("net0", "bc:24:11:5e:6f:70", "vmbr0", "virtio"), ("net1", "bc:24:11:5e:6f:71", "vmbr1", "e1000")]
    assert not s.warnings
    notes = " | ".join(s.notes)
    assert "virtual TPM" in notes and "unused0" in notes and "BitLocker" in notes


def test_linux_old_guests_and_things_that_cannot_move():
    s = pvesource.spec_from_config("pve3", 140, "stopped", LNX)
    assert (s.memory_mb, s.cpus, s.os_family, s.firmware, s.power_state) == (4096, 2, OSFamily.LINUX, Firmware.BIOS, "off")
    assert [d.label for d in s.disks] == ["virtio0"] and s.disks[0].controller == "virtio"
    old = pvesource.spec_from_config("pve3", 9, "stopped", {"name": "xp", "ostype": "wxp", "ide0": "local:9/vm-9-disk-0.raw,size=8G"})
    assert migrate.OLD_GUEST.search(old.guest_id) and old.os_family == OSFamily.WINDOWS      # the old-guest rules apply
    assert migrate.hv_layout(old, migrate.Options(storage="D:"))[:2] == (1, True)            # Gen 1, legacy adapter
    bad = pvesource.spec_from_config("pve3", 5, "stopped", {
        "name": "t", "template": 1, "lock": "backup", "scsi0": "/dev/disk/by-id/ata-WDC_1234,size=4T",
        "scsi1": "local:5/vm-5-disk-0.qcow2,size=10G", "hostpci0": "0000:01:00.0", "usb0": "spice"})
    text = " | ".join(bad.warnings)
    assert "template" in text and "locked on Proxmox (backup)" in text and "passed through from the node" in text
    assert [d.label for d in bad.disks] == ["scsi1"] and "hostpci0" in bad.notes[0] and "usb0" not in bad.notes[0]
    assert pvesource.size_bytes("856810K") == 856810 * 1024 and pvesource.size_bytes("1.5T") == int(1.5 * (1 << 40))
    assert pvesource.size_bytes("") == 0


# ---------------------------------------------------------------- the NBD client against a server written here
def _fake_nbd_server(conn, data: bytes, fail_at: int | None = None, hang_up_at: int | None = None):
    def run():
        try:
            conn.sendall(b"NBDMAGIC" + b"IHAVEOPT" + struct.pack(">H", 3))
            flags = struct.unpack(">I", conn.recv(4, socket.MSG_WAITALL))[0]
            assert conn.recv(8, socket.MSG_WAITALL) == b"IHAVEOPT"
            opt, length = struct.unpack(">II", conn.recv(8, socket.MSG_WAITALL))
            assert opt == 1 and length == 0
            conn.sendall(struct.pack(">QH", len(data), 0x1 | 0x2) + (b"" if flags & 2 else b"\0" * 124))
            while True:
                head = conn.recv(28, socket.MSG_WAITALL)
                if len(head) < 28:
                    return
                magic, _f, cmd, handle, off, ln = struct.unpack(">IHHQQI", head)
                assert magic == 0x25609513
                if cmd == 2:
                    return
                assert cmd == 0, "a read-only client sends nothing but reads"
                if hang_up_at is not None and off >= hang_up_at:
                    return
                err = 5 if (fail_at is not None and off >= fail_at) else 0
                conn.sendall(struct.pack(">IIQ", 0x67446698, err, handle) + (b"" if err else data[off:off + ln]))
        finally:
            conn.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _pair(data, **kw):
    a, b = socket.socketpair()
    return a, _fake_nbd_server(b, data, **kw)


def test_nbd_reader_returns_every_byte_in_order():
    data = os.urandom(9 * 1024 * 1024 + 123)
    sock, t = _pair(data)
    closed = []
    with nbd.Reader(sock, on_close=lambda: closed.append(1)) as r:
        assert r.size == len(data)
        got, buf = bytearray(), bytearray(4 << 20)
        while True:
            n = r.readinto(memoryview(buf))
            if not n:
                break
            got += buf[:n]
        assert bytes(got) == data and r.read(10) == b""
    t.join(5)
    assert closed == [1] and not t.is_alive()             # it said goodbye and the server left


def test_nbd_reader_stops_on_errors_and_says_why():
    sock, _ = _pair(b"x" * 8192, fail_at=4096)
    r = nbd.Reader(sock)
    assert r.read(4096) == b"x" * 4096
    with pytest.raises(nbd.NBDError, match="read error 5 at byte 4096"):
        r.read(4096)
    sock, _ = _pair(b"x" * 8192, hang_up_at=4096)
    r = nbd.Reader(sock, describe_failure=lambda: "qemu-nbd: disk went away")
    r.read(4096)
    with pytest.raises(nbd.NBDError, match="qemu-nbd: disk went away"):
        r.read(4096)
    a, b = socket.socketpair()
    b.sendall(b"SSH-2.0-not-nbd!!!")
    b.close()
    with pytest.raises(nbd.NBDError, match="did not answer like an NBD server"):
        nbd.Reader(a)


def test_serve_command_is_quoted_read_only_and_cleans_up():
    cmd = nbd.serve_command("/mnt/pve/NAS 1/images/117/vm-117-disk-1.qcow2; rm -rf /", "qcow2")
    assert "'/mnt/pve/NAS 1/images/117/vm-117-disk-1.qcow2; rm -rf /'" in cmd       # one quoted argument, never shell text
    assert "--read-only" in cmd and "umask 077" in cmd and cmd.count('rm -rf "$d"') == 2
    assert "/run/ferry-nbd.XXXXXX" in cmd and "--persistent" not in cmd and "--fork" not in cmd
    with pytest.raises(ValueError):
        nbd.serve_command("/x", "vhdx; reboot")
    if shutil.which("sh"):
        subprocess.run(["sh", "-n", "-c", cmd], check=True)


# ---------------------------------------------------------------- a Proxmox cluster and a Hyper-V host, simulated
class _Node:
    def __init__(self, api, path):
        self.api, self.path = api, path

    def __call__(self, x):
        return _Node(self.api, self.path + [str(x)])

    def __getattr__(self, name):
        return _Node(self.api, self.path + [name])

    def get(self, **kw):
        p = self.path
        if p[-1] == "content":
            return list(self.api.src.content.get(p[-2], []))
        if p[-1] == "snapshot":
            return [{"name": n} for n in self.api.src.snapshots] + [{"name": "current"}]
        raise AssertionError(f"unexpected API read {'/'.join(p)}")

    def post(self, **kw):
        raise AssertionError(f"the source was written to: POST {'/'.join(self.path)} {kw}")

    put = delete = post


class _Api:
    def __init__(self, src):
        self.src = src

    def nodes(self, n):
        return _Node(self, ["nodes", n])


class _Ssh:
    def __init__(self, src):
        self.src = src

    def run(self, cmd, check=True, timeout=None):
        self.src.ssh_cmds.append(cmd)
        missing = cmd.startswith("command -v ") and cmd.split()[-1] in self.src.missing_tools
        return type("R", (), {"code": 1 if missing else 0, "stdout": "", "stderr": ""})()


class FakePveSource:
    """What pvesource needs from a Proxmox connector. Any write to the API fails the test."""
    platform = "proxmox"
    list_vms, get_vm, open_stream = ProxmoxConnector.list_vms, ProxmoxConnector.get_vm, ProxmoxConnector.open_stream

    def __init__(self, vms, kinds=None, paths=None, content=None):
        self.ep = Endpoint(name="px", type="proxmox", host="172.16.0.44", user="root@pam")
        self.vms, self.kinds, self.paths = vms, kinds or {"NAS1": "nfs", "local-lvm": "lvmthin"}, paths or {}
        self.content, self.snapshots, self.missing_tools = content or {}, [], set()
        self.api, self.ssh, self.ssh_host, self.node = _Api(self), _Ssh(self), "172.16.0.47", None
        self.ssh_cmds, self.shutdowns, self.agent, self.guest_out, self.ran = [], [], True, {}, []

    def audit_data(self):
        return [dict(v) for v in self.vms], {}

    def set_node(self, n):
        self.node = n

    def storage_kind(self, st):
        return self.kinds.get(st, "")

    def status(self, vmid):
        return next(v["status"] for v in self.vms if v["vmid"] == vmid)

    def shutdown(self, vmid):
        self.shutdowns.append(vmid)
        next(v for v in self.vms if v["vmid"] == vmid)["status"] = "stopped"

    def agent_ping(self, vmid):
        return self.agent and self.status(vmid) == "running"

    def agent_exec(self, vmid, command, timeout=120, with_code=False):
        self.ran.append(command)
        script = _decode(command)
        key = "linux" if command[0] == "/bin/sh" else "capture" if "FERRYNET" in script else "probe"
        out = self.guest_out.get(key, "")
        if isinstance(out, Exception):
            raise out
        return (0, out) if with_code else out

    def volume_path(self, volid):
        return self.paths[volid]


def _decode(command) -> str:
    import base64

    try:
        return base64.b64decode(command[-1]).decode("utf-16-le")
    except Exception:  # noqa: BLE001
        return " ".join(command)


class FakeHyperV:
    platform = "hyperv"

    def __init__(self, tmp):
        self.ep = Endpoint(name="hv", type="hyperv", host="10.0.0.9", user="admin")
        self.tmp, self.files, self.calls, self.vms = tmp, {}, [], []

    def host_info(self):
        return {"Caption": "Windows Server 2022", "Build": 20348, "LPs": 16, "MemTotal": 64 * GiB, "MemFree": 32 * GiB,
                "Switches": ["LAN"], "VMs": self.vms, "VmPath": "D:\\Hyper-V"}

    def storage(self):
        return [StoragePool("D:", 4096 * GiB, 2048 * GiB, "ntfs")]

    def vm_root(self, vol, name):
        return f"D:\\Hyper-V\\{name}"

    def dir_has_files(self, d):
        return False

    def makedirs(self, d):
        self.calls.append(("makedirs", d))

    def _local(self, p):
        return os.path.join(self.tmp, p.replace("\\", "_").replace(":", ""))

    def open_write(self, p, mode="wb"):
        self.files[p] = self._local(p)
        return open(self.files[p], mode)

    def convert_to_vhdx(self, vhd, vhdx, ev=None):
        shutil.copyfile(self.files[vhd], self._local(vhdx))
        self.files[vhdx] = self._local(vhdx)

    def vhdx_content_hash(self, vhdx, size, ev=None):
        with open(self.files[vhdx], "rb") as f:
            return hashlib.sha256(f.read(size)).hexdigest()

    def file_hash(self, p, ev=None):
        with open(self.files[p], "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()

    def remove_file(self, p):
        self.calls.append(("remove_file", p))

    def create_vm(self, name, root, gen, cpus, memory_mb, os_family):
        self.calls.append(("create_vm", name, gen, cpus, memory_mb, os_family.value))

    def attach_disk(self, name, path, ctrl, num, loc):
        self.calls.append(("attach", path, ctrl, num, loc))

    def add_nic(self, name, switch, mac, legacy):
        self.calls.append(("nic", switch, mac, legacy))

    def set_first_boot_disk(self, name):
        self.calls.append(("first_boot", name))

    def remove_vm(self, name):
        self.calls.append(("remove_vm", name))

    def remove_tree(self, d):
        self.calls.append(("remove_tree", d))


def _content(vmid, **sizes):
    return [{"volid": v, "size": s, "used": s // 2, "format": v.rsplit(".", 1)[-1] if "." in v else "raw"}
            for v, s in sizes.items()]


def _win_source(status="running"):
    src = FakePveSource([{"node": "pve4", "vmid": 117, "status": status, "cfg": WIN}])
    src.content = {"NAS1": [
        {"volid": "NAS1:117/vm-117-disk-1.qcow2", "size": 150 * GiB + 512, "used": 60 * GiB, "format": "qcow2"},
        {"volid": "NAS1:117/vm-117-disk-2.qcow2", "size": 40 * GiB, "used": 1 * GiB, "format": "qcow2"}]}
    return src


# ---------------------------------------------------------------- get_vm: exact sizes, formats, limits
def test_get_vm_takes_exact_sizes_from_the_storage_and_names_what_it_cannot_read():
    src = _win_source()
    src.snapshots = ["before-update", "ok"]
    s = src.get_vm("StdDomain")
    assert src.node == "pve4"
    assert s.disks[0].capacity_bytes == 150 * GiB + 512 and s.disks[0].extra["format"] == "qcow2"     # not the rounded "150G"
    assert s.disks[0].used_bytes == 60 * GiB and s.disks[0].extra["storage_type"] == "nfs" and s.disks[0].thin
    assert not s.warnings and any("2 snapshot(s) stay on Proxmox" in n for n in s.notes)
    assert not s.has_snapshots                                    # Proxmox snapshots don't stop a read of the current state
    ceph = FakePveSource([{"node": "pve1", "vmid": 7, "status": "stopped",
                           "cfg": {"name": "c", "ostype": "l26", "scsi0": "ceph:vm-7-disk-0,size=10G"}}], kinds={"ceph": "rbd"})
    assert "type rbd" in ceph.get_vm("c").warnings[0]
    with pytest.raises(LookupError, match="not found"):
        src.get_vm("nobody")
    twins = FakePveSource([{"node": "pve1", "vmid": 1, "status": "stopped", "cfg": {"name": "web"}},
                           {"node": "pve2", "vmid": 2, "status": "stopped", "cfg": {"name": "web"}}])
    with pytest.raises(LookupError, match=r"2 VMs on px are called 'web' \(pve1/1, pve2/2\)"):
        twins.get_vm("web")
    assert [v.name for v in src.list_vms()] == ["StdDomain"]


# ---------------------------------------------------------------- the guest: can it boot on Hyper-V?
def test_windows_probe_is_a_warning_never_a_stop():
    ok = pvesource.parse_hv_probe("x\nFERRYHV vmbus=0/ storvsc=0/ intelide=0/ atapi=0/\n", 2)
    assert ok.status == OK and "Generation 2" in ok.detail
    off = pvesource.parse_hv_probe("FERRYHV vmbus=0/ storvsc=3/ intelide=0/3 atapi=0/", 2)
    assert off.status == WARN and "storvsc is not set to load at start-up" in off.detail and "start 3" in off.detail
    assert "not changed" in off.detail
    gen1 = pvesource.parse_hv_probe("FERRYHV vmbus=0/ storvsc=3/ intelide=0/3 atapi=0/", 1)
    assert gen1.status == WARN and "intelide" in gen1.detail and "override 3" in gen1.detail
    gone = pvesource.parse_hv_probe("FERRYHV vmbus=/ storvsc=/ intelide=0/ atapi=0/", 2)
    assert "vmbus: not present" in gone.detail
    assert pvesource.parse_hv_probe("", 2).status == WARN


def test_linux_probe_stops_only_on_a_definite_no():
    mods = pvesource.LINUX_MODULES["hyperv"]
    good = pvesource.parse_linux_probe("FERRYMOD kernel=6.1.0-18 hv_vmbus=builtin hv_storvsc=initramfs fstab=0", mods, "Hyper-V")
    assert [c.status for c in good] == [OK]
    no = pvesource.parse_linux_probe("FERRYMOD kernel=5.14.0-70.el9 hv_vmbus=initramfs hv_storvsc=missing fstab=1", mods, "Hyper-V")
    assert [c.status for c in no] == [FAIL, FAIL] and "dracut -f --add-drivers" in no[0].detail and "hv_netvsc" in no[0].detail
    assert "/etc/fstab" in no[1].detail and "UUID=" in no[1].detail
    unsure = pvesource.parse_linux_probe("FERRYMOD kernel=2.6.32 hv_vmbus=unknown hv_storvsc=unknown fstab=0", mods, "Hyper-V")
    assert [c.status for c in unsure] == [WARN]
    assert pvesource.parse_linux_probe("garbage", mods, "Hyper-V")[0].status == WARN


def test_guest_scripts_only_read():
    ps = pvesource.HV_PROBE_PS
    for a, b in ("{}", "()"):
        assert ps.count(a) == ps.count(b)
    assert ps.count("'") % 2 == 0 and ps.count('"') % 2 == 0
    for word in ("Set-", "New-", "Remove-", "Start-", "Stop-", "reg add", "sc config", "bcdedit"):
        assert word not in ps
    sh = pvesource.linux_probe_sh(("hv_vmbus", "hv_storvsc"))
    for bad in ("rm ", "dracut", "update-initramfs", " > /", ">>", "sed -i", "tee "):
        assert bad not in sh
    assert "hv_vmbus=$(has hv_vmbus) hv_storvsc=$(has hv_storvsc)" in sh
    if shutil.which("sh"):
        subprocess.run(["sh", "-n", "-c", sh], check=True)
        out = subprocess.run(["sh", "-c", sh], capture_output=True, text=True).stdout
        assert pvesource.parse_linux_probe(out, ("hv_vmbus", "hv_storvsc"), "Hyper-V")     # it answers in the agreed form


def test_a_guest_that_cannot_be_asked_is_reported_not_guessed():
    src = _win_source("stopped")
    s = src.get_vm("StdDomain")
    c = pvesource.guest_checks(src, s, 2)
    assert c[0].status == WARN and "the VM is off" in c[0].detail and src.ran == []
    src = _win_source()
    src.agent = False
    c = pvesource.guest_checks(src, src.get_vm("StdDomain"), 2)
    assert c[0].status == WARN and "guest agent doesn't answer" in c[0].detail
    src = _win_source()
    src.guest_out = {"probe": RuntimeError("guest-exec is disabled")}
    c = pvesource.guest_checks(src, src.get_vm("StdDomain"), 2)
    assert c[0].status == WARN and "would not run" in c[0].detail


# ---------------------------------------------------------------- the plan
def _plan(src, dst, name="StdDomain", **kw):
    return migrate.plan(src, dst, name, migrate.Options(storage="D:", bridge="LAN", shutdown=True, **kw))


def test_plan_names_the_vm_its_node_and_what_will_not_travel(tmp_path):
    src = _win_source()
    src.guest_out = {"probe": "FERRYHV vmbus=0/ storvsc=0/ intelide=0/ atapi=0/"}
    spec, pf = _plan(src, FakeHyperV(str(tmp_path)))
    by = {c.name: c for c in pf.checks}
    assert pf.passed
    assert "VM 117 on node pve4" in by["Source VM"].detail and "not changed or deleted" in by["Source VM"].detail
    assert by["Tools on the source node"].status == OK and by["Windows start-up drivers for Hyper-V"].status == OK
    assert by["Source VM powered off"].status == WARN                         # running: Ferry will shut it down
    assert "starts it on DHCP" in by["Network settings inside Windows"].detail
    assert any(c.name == "Good to know" and "virtual TPM" in c.detail for c in pf.checks)
    assert by["VM generation"].detail.startswith("Generation 2")
    assert "SCSI 0:0, SCSI 0:1" in by["Hardware mapping"].detail and "MACs kept" in by["Hardware mapping"].detail
    assert src.shutdowns == []                                                # a plan changes nothing


def test_plan_refuses_what_is_not_built_or_not_ready(tmp_path):
    src = _win_source()

    class Px:
        platform = "proxmox"
    _, pf = migrate.plan(src, Px(), "StdDomain", migrate.Options(storage="x"))
    assert not pf.passed and "can be migrated to Hyper-V for now" in pf.checks[-1].detail
    src.missing_tools = {"socat"}
    _, pf = _plan(src, FakeHyperV(str(tmp_path)))
    fail = [c for c in pf.checks if c.status == FAIL]
    assert [c.name for c in fail] == ["Tools on the source node"] and "apt install socat" in fail[0].detail
    assert not any(c.name == "Hyper-V host" for c in pf.checks)               # stopped at the source
    off = _win_source()
    _, pf = migrate.plan(off, FakeHyperV(str(tmp_path)), "StdDomain", migrate.Options(storage="D:", bridge="LAN"))
    assert any(c.name == "Source VM powered off" and c.status == FAIL for c in pf.checks)   # running and no leave to stop it


# ---------------------------------------------------------------- the whole road, with a real qemu-nbd
def _image(path, size, fmt, seed):
    raw = str(path) + ".src"
    with open(raw, "wb") as f:
        f.truncate(size)
        for i, off in enumerate((0, size // 3, size - 8192)):
            f.seek(off)
            f.write(hashlib.sha256(f"{seed}{i}".encode()).digest() * 128)
    subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", fmt, raw, str(path)], check=True)
    with open(raw, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _real_source(tmp_path, monkeypatch, status="running"):
    a, b = tmp_path / "vm-117-disk-1.qcow2", tmp_path / "vm-117-disk-2.qcow2"
    ha, hb = _image(a, 24 << 20, "qcow2", "boot"), _image(b, 8 << 20, "qcow2", "data")
    src = FakePveSource([{"node": "pve4", "vmid": 117, "status": status, "cfg": WIN}],
                        paths={"NAS1:117/vm-117-disk-1.qcow2": str(a), "NAS1:117/vm-117-disk-2.qcow2": str(b)})
    src.content = {"NAS1": [{"volid": "NAS1:117/vm-117-disk-1.qcow2", "size": 24 << 20, "format": "qcow2"},
                            {"volid": "NAS1:117/vm-117-disk-2.qcow2", "size": 8 << 20, "format": "qcow2"}]}
    src.guest_out = {"probe": "FERRYHV vmbus=0/ storvsc=0/ intelide=0/ atapi=0/",
                     "capture": 'FERRYNET=[{"mac":"BC-24-11-5E-6F-70","alias":"Ethernet","dhcp":"Disabled","addresses":'
                                '[{"ip":"172.16.0.75","prefix":21,"family":"IPv4"}],"gateways":["172.16.0.17"],'
                                '"dns4":["172.16.1.1"],"dns6":[],"category":"Private"}]'}

    def spawn(c, command):
        return subprocess.Popen(["bash", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0), lambda: None
    monkeypatch.setattr(pvesource, "_spawn", spawn)
    monkeypatch.setattr(pvesource, "NBD_BASE", str(tmp_path))
    return src, ha, hb


@needs_qemu
def test_proxmox_vm_reaches_hyperv_byte_for_byte(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate, "REPORT_DIR", tmp_path / "reports")
    src, ha, hb = _real_source(tmp_path, monkeypatch)
    hv_dir = tmp_path / "hv"
    hv_dir.mkdir()
    dst = FakeHyperV(str(hv_dir))
    rep = migrate.run(src, dst, "StdDomain", migrate.Options(storage="D:", bridge="LAN", shutdown=True), Events())
    assert rep.result == "success", rep.error
    assert src.shutdowns == [117] and rep.source_ident == "pve4/117"          # shut down once, by Ferry, cleanly
    assert [d.sha256 for d in rep.disks] == [ha, hb]                           # the boot disk first
    assert all(d.verified and d.checksum_match and d.compare_identical for d in rep.disks)
    made = [c for c in dst.calls if c[0] in ("create_vm", "attach", "nic", "first_boot")]
    assert made[0] == ("create_vm", "StdDomain", 2, 8, 8192, "windows")
    assert [c[2:] for c in made if c[0] == "attach"] == [("SCSI", 0, 0), ("SCSI", 0, 1)]
    assert made[1][1].endswith("StdDomain-disk0.vhdx")
    assert [c[1:] for c in made if c[0] == "nic"] == [("LAN", "bc:24:11:5e:6f:70", False), ("LAN", "bc:24:11:5e:6f:71", False)]
    assert made[-1] == ("first_boot", "StdDomain")
    notes = " | ".join(rep.notes)
    assert "The VM on Proxmox (pve4/117) is unchanged and switched off" in notes
    assert "172.16.0.75/21" in notes and rep.network[0]["gateways"] == ["172.16.0.17"]
    # the node is left as it was: no socket folder, no server, and nothing but reads over SSH
    assert not [p for p in os.listdir(tmp_path) if p.startswith("ferry-nbd")]
    assert all(c.startswith(("true", "command -v")) for c in src.ssh_cmds)


@needs_qemu
def test_lvm_volumes_are_switched_on_for_the_read_and_off_again(tmp_path, monkeypatch):
    src, _, _ = _real_source(tmp_path, monkeypatch, status="stopped")
    src.kinds["NAS1"] = "lvmthin"
    subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", str(tmp_path / "vm-117-disk-2.qcow2"),
                    str(tmp_path / "lv.raw")], check=True)
    src.paths["NAS1:117/vm-117-disk-2.qcow2"] = str(tmp_path / "lv.raw")
    src.content["NAS1"][1]["format"] = "raw"
    spec = src.get_vm("StdDomain")
    disk = spec.disks[1]
    with src.open_stream(disk) as r:
        assert len(r.read(4096)) == 4096
    assert "activate_volumes" in src.ssh_cmds[0] and "deactivate_volumes" in src.ssh_cmds[-1]
    assert src.ssh_cmds[0].endswith("-- NAS1:117/vm-117-disk-2.qcow2")
    # never read while the VM runs
    src.vms[0]["status"] = "running"
    with pytest.raises(RuntimeError, match="not off"):
        with src.open_stream(disk):
            pass


@needs_qemu
def test_a_copy_that_fails_after_the_shutdown_says_the_vm_is_still_off(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate, "REPORT_DIR", tmp_path / "reports")
    src, _, _ = _real_source(tmp_path, monkeypatch)
    os.remove(tmp_path / "vm-117-disk-2.qcow2")                # the second disk can't be opened
    hv_dir = tmp_path / "hv"
    hv_dir.mkdir()
    dst = FakeHyperV(str(hv_dir))
    rep = migrate.run(src, dst, "StdDomain", migrate.Options(storage="D:", bridge="LAN", shutdown=True), Events())
    assert rep.result == "failed"
    assert "could not be read on the node" in rep.error and "No such file" in rep.error
    assert "StdDomain was shut down for the copy and is still off on Proxmox, unchanged" in rep.error
    assert not any(c[0] == "create_vm" for c in dst.calls)
    assert not [p for p in os.listdir(tmp_path) if p.startswith("ferry-nbd")]


@needs_qemu
def test_real_qemu_nbd_serves_qcow2_raw_and_vmdk_and_respects_locks(tmp_path):
    want = _image(tmp_path / "d.qcow2", 16 << 20, "qcow2", "x")
    for fmt in ("raw", "vmdk"):
        subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", fmt, str(tmp_path / "d.qcow2"), str(tmp_path / f"d.{fmt}")], check=True)
    for fmt in ("qcow2", "raw", "vmdk"):
        p = subprocess.Popen(["bash", "-c", nbd.serve_command(str(tmp_path / f"d.{fmt}"), fmt, base=str(tmp_path))],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        sock = pvesource._PipeSock(p)
        h = hashlib.sha256()
        with nbd.Reader(sock, describe_failure=sock.stderr_text) as r:
            assert r.size == 16 << 20
            while chunk := r.read():
                h.update(chunk)
        assert h.hexdigest() == want, fmt
        assert p.wait(timeout=20) == 0
    # a writer holds the image (a running VM): the read is refused with words a person can act on
    w = subprocess.Popen(["qemu-nbd", "--format=qcow2", f"--socket={tmp_path}/w.sock", str(tmp_path / "d.qcow2")])
    try:
        import time

        time.sleep(0.8)
        p = subprocess.Popen(["bash", "-c", nbd.serve_command(str(tmp_path / "d.qcow2"), "qcow2", base=str(tmp_path))],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        sock = pvesource._PipeSock(p)
        with pytest.raises(nbd.NBDError, match="the disk is in use .* must be off"):
            nbd.Reader(sock, describe_failure=sock.stderr_text)
    finally:
        w.kill()
        w.wait()
    assert not [x for x in os.listdir(tmp_path) if x.startswith("ferry-nbd")]


# ====================================================================== GUI (desktops only; CI runners have no Qt)
@pytest.fixture
def qt(tmp_path, monkeypatch):
    try:
        import PySide6.QtWidgets  # noqa: F401
    except ImportError as e:
        pytest.skip(f"Qt widgets not available: {e}")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    from PySide6.QtWidgets import QApplication, QMessageBox

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
    return app


def _eps():
    return {"vc": Endpoint(name="vc", type="vmware", host="h", user="u"),
            "px": Endpoint(name="px", type="proxmox", host="172.16.0.44", user="root@pam"),
            "hv": Endpoint(name="hv", type="hyperv", host="10.0.0.9", user="admin")}


def test_migrate_page_takes_a_proxmox_vm_to_hyperv_and_names_it_before_starting(qt, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from ferry.gui import migrate_page, workers
    from ferry.preflight import Check, PreflightResult

    jobs = []
    monkeypatch.setattr(workers, "start", lambda fn, *a, on_done=None, on_error=None, **k: jobs.append((fn, a, on_done)))
    p = migrate_page.MigratePage()
    p.set_endpoints(_eps())
    assert migrate_page.SOURCE_TYPES == ("vmware", "esxssh", "proxmox")
    p.dst_combo.setCurrentIndex(p.dst_combo.findData("px"))          # left over from a VMware migration
    p.src_combo.setCurrentIndex(p.src_combo.findData("px"))
    assert p.dst_combo.currentData() == "hv"                          # Proxmox -> Proxmox isn't a route: Hyper-V was chosen
    assert jobs[-1][0] is migrate_page.job_list_vms and jobs[-1][1][0].name == "px"
    spec = pvesource.spec_from_config("pve4", 117, "running", WIN)
    jobs[-1][2]([spec])
    assert p.vm_table.item(0, 0).text() == "StdDomain" and p.vm_table.item(0, 8).text() == "VM 117 on pve4"
    p.vm_table.selectRow(0)
    p._goto(1)
    p._show_dest(("hyperv", [StoragePool("D:", 4096 * GiB, 2048 * GiB, "ntfs")], ["LAN"], [], None))
    assert p._route_ok() and "not changed or deleted" in p.verify_note.text()
    p.shutdown.setChecked(True)
    p._goto(2)
    jobs[-1][2]((spec, PreflightResult([Check("x", "ok", "fine")])))
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda parent, title, text, *a, **k: (asked.append(text), QMessageBox.No)[1])
    n = len(jobs)
    assert not p._start()
    assert "StdDomain: VM 117 on node pve4" in asked[0] and "shut down on Proxmox first" in asked[0]
    assert "not changed or deleted" in asked[0] and len(jobs) == n   # "No": nothing was started


def test_result_lists_what_the_user_has_to_do(qt, monkeypatch):
    from ferry.gui import migrate_page, workers

    monkeypatch.setattr(workers, "start", lambda *a, **k: None)
    p = migrate_page.MigratePage()
    p.set_endpoints(_eps())
    rep = migrate.Report(vm="StdDomain", source="px", destination="hv:D:", started="2026-12-16T18:00:00+00:00",
                         vmid="D:\\Hyper-V\\StdDomain", result="success", boot="passed: heartbeat OK",
                         notes=["The VM on Proxmox (pve4/117) is unchanged and switched off.",
                                "Static IP settings to enter again in the new VM: Ethernet: 172.16.0.75/21"])
    p._migrate_done(rep)
    text = p.run_banner.text()
    assert "migrated as Hyper-V VM" in text and "• The VM on Proxmox (pve4/117)" in text and "172.16.0.75/21" in text


def test_home_page_knows_the_new_route(qt):
    from ferry.gui import home

    h = home.HomePage()
    h.set_endpoints({k: v for k, v in _eps().items() if k == "px"})
    assert not h.a_migrate.btn.isEnabled() and "Hyper-V host for your Proxmox VMs" in h.banner.text()
    h.set_endpoints({k: v for k, v in _eps().items() if k != "vc"})
    assert h.a_migrate.btn.isEnabled() and h.banner.isHidden()        # Proxmox and Hyper-V alone make a route
    assert home.NEW[0][0] == "Proxmox as a source"
