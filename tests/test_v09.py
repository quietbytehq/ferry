"""v0.9: direct-from-ESXi copy, streaming into thin volumes, fast verify, parallel import checksum."""

import hashlib
import re
import shlex

import pytest

from ferry import migrate
from ferry.events import Events
from ferry.migrate import Options, Report, _host_pin, _run_proxmox
from ferry.models import Disk, Firmware, OSFamily, VMSpec
from ferry.preflight import SpaceInputs, space_checks, space_need
from ferry.sshrun import Result

DATA_HASH = hashlib.sha256(b"disk").hexdigest()
THUMB = "25:CB:37:85:ED:28:52:1D:34:9B:15:AD:5B:4D:39:E5:51:8A:A3:7A"
PIN = "q" * 43 + "="


class FakeChan:
    def exit_status_ready(self):
        return True

    def recv_exit_status(self):
        return 0

    def recv_ready(self):
        return False


class FakeSSH:
    def __init__(self, size, direct_fails=False, readback=DATA_HASH, cert_fp=THUMB):
        self.size, self.direct_fails, self.readback, self.cert_fp = size, direct_fails, readback, cert_fp
        self.cmds, self.files, self.started, self.stdin = [], {}, [], []

    def write_file(self, path, content, mode=0o600):
        self.files[path] = content

    def start(self, cmd, stdin_data=None):
        assert cmd.startswith("setsid -w bash -c ")
        cmd = shlex.split(cmd)[-1]         # the script inside bash -c '…'
        self.started.append(cmd)
        self.stdin.append(stdin_data)
        if self.direct_fails and "vmware_cgi_ticket" in stdin_data and f"pinnedpubkey sha256//{PIN}" in cmd:
            ch = FakeChan()
            ch.recv_exit_status = lambda: 22
            return ch
        return FakeChan()

    def run(self, cmd, check=True, timeout=None):
        self.cmds.append(cmd)
        if "openssl s_client" in cmd:
            return Result(0, f"sha1 Fingerprint={self.cert_fp}\n{PIN}\n", "")
        if cmd.startswith("grep -o 'FERRYSIZE"):
            return Result(0, f"FERRYSIZE={self.size}\n", "")
        if ".sha256" in cmd and cmd.startswith("cat"):
            return Result(0, DATA_HASH + "  -\n", "")
        if ".verify" in cmd and cmd.startswith("cat"):
            return Result(0, DATA_HASH + "  /x\n", "")
        if cmd.startswith("stat -c %s"):
            return Result(0, str(self.size), "")
        return Result(0, "", "")

    def run_cancellable(self, cmd, ev=None, check=True):
        self.cmds.append(cmd)
        if "| sha256sum" in cmd:
            return Result(0, self.readback + "  -\n", "")
        return Result(0, "", "")


class FakeDst:
    platform = "proxmox"

    def __init__(self, kind, ssh):
        self.kind, self.ssh = kind, ssh
        self.node, self.staging_dir = "pve4", "/var/lib/vz/ferry-staging"
        self.ep = type("E", (), {"name": "px"})()
        self.attached, self.imports, self.allocs = {}, [], []

    def set_node(self, n):
        self.node = n

    def create_vm_retry(self, *a, **k):
        return 128

    zeroing = True

    def thin_zeroing(self, st):
        return self.zeroing

    def storage_kind(self, st):
        return self.kind

    def disk_format(self, st):
        return "raw" if self.kind != "nfs" else "qcow2"

    def alloc_volume(self, vmid, st, size):
        self.allocs.append((vmid, st, size))
        return f"{st}:vm-{vmid}-disk-{len(self.allocs) - 1}"

    def attach_disk(self, vmid, slot, vol):
        self.attached[slot] = vol

    def volume_path(self, vol):
        return "/dev/pve/" + vol.split(":")[1]

    def import_disk(self, vmid, f, st, fmt, ev, alongside=None):
        self.imports.append((f, alongside))
        return f"{st}:128/vm-128-disk-0.{fmt}"

    def set_boot(self, vmid, slot):
        self.boot = slot


class FakeSrc:
    platform = "vmware"
    is_vcenter = True

    def __init__(self):
        self.ep = type("E", (), {"host": "172.16.1.254", "user": "u", "legacy_tls": False, "password": lambda s: "p"})()
        self.spki = "sha256//vc"

    def direct_read(self, disk):
        return {"url": "https://172.16.0.60/folder/x-flat.vmdk?dcPath=ha-datacenter&dsName=ds", "host": "172.16.0.60",
                "cookie": "vmware_cgi_ticket=T123", "thumbprint": THUMB}

    def disk_url(self, disk):
        return "https://172.16.1.254/folder/x-flat.vmdk?dcPath=DC&dsName=ds"


def spec(size=1 << 30):
    d = Disk("Hard disk 1", size, size // 2, "[ds] x/x.vmdk", extra={"host": "172.16.0.60", "flat": "x/x-flat.vmdk",
                                                                      "datastore": "ds", "datacenter": "DC"})
    return VMSpec("vm", "vmware", 1, 1, 1024, Firmware.BIOS, OSFamily.LINUX, "ubuntu64Guest", "off", False, [d])


def run(kind="lvmthin", **kw):
    size = 1 << 30
    ssh = FakeSSH(size, **{k: kw.pop(k) for k in ("direct_fails", "readback", "cert_fp") if k in kw})
    dst = FakeDst(kind, ssh)
    opt = Options(storage="local-data-pvx" if kind != "nfs" else "NAS1", **kw)
    rep = Report("vm", "vc", "px", "now")
    _run_proxmox(FakeSrc(), dst, spec(size), opt, Events(), rep)
    return dst, ssh, rep


def test_stream_into_thin_volume_direct_from_esxi():
    dst, ssh, rep = run("lvmthin")
    d = rep.disks[0]
    assert dst.allocs == [(128, "local-data-pvx", 1 << 30)]
    assert dst.attached["scsi0"] == "local-data-pvx:vm-128-disk-0"
    assert dst.imports == []                                    # no staging + import pass
    pull = ssh.started[0]
    assert "of=/dev/pve/vm-128-disk-0" in pull and f"--pinnedpubkey sha256//{PIN} " in pull
    assert "vmware_cgi_ticket=T123" not in pull and " -K - " in pull   # the ticket goes in on stdin only
    assert ssh.stdin[0] == 'header = "Cookie: vmware_cgi_ticket=T123"\n' and ssh.files == {}
    assert d.route == "direct from ESXi 172.16.0.60" and d.verified and d.checksum_match and d.compare_identical
    assert any(c.startswith("head -c 1073741824 /dev/pve/vm-128-disk-0 | sha256sum") for c in ssh.cmds)


def test_fast_verify_skips_readback():
    dst, ssh, rep = run("lvmthin", fast_verify=True)
    assert not any("| sha256sum" in c for c in ssh.cmds)
    assert rep.disks[0].verified and rep.disks[0].checksum_match is None


def test_readback_mismatch_fails():
    with pytest.raises(RuntimeError, match="differs from what was received"):
        run("lvmthin", readback="0" * 64)


def test_wrong_host_certificate_falls_back_to_vcenter():
    dst, ssh, rep = run("lvmthin", cert_fp="AA:" * 19 + "AA")
    assert rep.disks[0].route.startswith("through vCenter")
    assert "172.16.1.254/folder" in ssh.started[0]


def test_direct_failure_retries_through_vcenter_without_sparse():
    dst, ssh, rep = run("lvmthin", direct_fails=True)
    assert len(ssh.started) == 2
    assert any(c.startswith("blkdiscard -f /dev/pve/vm-128-disk-0") for c in ssh.cmds)   # emptied before the retry
    assert "u:p" in ssh.stdin[1] and ssh.files == {}                                     # vCenter login on stdin, not on disk
    assert rep.disks[0].route.startswith("through vCenter")


def test_nfs_qcow2_stages_and_checksums_alongside_import():
    dst, ssh, rep = run("nfs")
    assert dst.allocs == []
    (f, alongside), = dst.imports
    assert f.endswith("128-disk0.raw") and alongside.startswith("sha256sum ") and ".verify" in alongside
    assert any(c.startswith("qemu-img compare") for c in ssh.cmds)
    assert rep.disks[0].checksum_match and rep.disks[0].compare_identical


def test_nfs_fast_verify_no_compare():
    dst, ssh, rep = run("nfs", fast_verify=True)
    assert dst.imports[0][1] is None
    assert not any(c.startswith("qemu-img compare") for c in ssh.cmds)


def test_direct_off_uses_vcenter():
    dst, ssh, rep = run("lvmthin", direct_esxi=False)
    assert "172.16.1.254/folder" in ssh.started[0]


def test_limit_rate():
    dst, ssh, rep = run("lvmthin", limit_mbps=50)
    assert "--limit-rate 50M" in ssh.started[0]


def test_host_pin_checks_thumbprint():
    dst = FakeDst("lvmthin", FakeSSH(1))
    assert _host_pin(dst, "172.16.0.60", THUMB.lower()) == "sha256//" + PIN
    with pytest.raises(RuntimeError, match="not the one vCenter reports"):
        _host_pin(dst, "172.16.0.60", "BB:" * 19 + "BB")


def test_space_no_staging():
    s = spec(10 << 30)
    need = space_need(s, SpaceInputs(target_free=1 << 40, staging_free=0, same_filesystem=False, no_staging=True))
    assert need.staging == 0
    checks = {c.name: c for c in space_checks(s, SpaceInputs(target_free=1 << 40, staging_free=0, same_filesystem=False,
                                                             no_staging=True))}
    assert checks["Staging space on destination host"].status == "ok"


def test_alloc_volume_picks_free_name():
    from ferry.connectors.proxmox import ProxmoxConnector

    posted = {}

    class Content:
        def get(self, vmid):
            return [{"volid": "local-lvm:vm-128-disk-0"}, {"volid": "local-lvm:vm-128-disk-1"}]

        def post(self, **kw):
            posted.update(kw)
            return f"local-lvm:{kw['filename']}"

    class Api:
        def nodes(self, n):
            return self

        def storage(self, s):
            return self

        content = Content()

    c = ProxmoxConnector.__new__(ProxmoxConnector)
    c.api, c.node = Api(), "pve4"
    assert c.alloc_volume(128, "local-lvm", 1000) == "local-lvm:vm-128-disk-2"
    assert posted["size"] == "1" and posted["format"] == "raw"      # plain KiB: the API rejects a "K" suffix


def test_options_roundtrip_new_fields():
    from ferry.migrate import options_from_dict, options_to_dict

    o = options_from_dict(options_to_dict(Options(storage="x", fast_verify=True, limit_mbps=30, direct_esxi=False)))
    assert (o.fast_verify, o.limit_mbps, o.direct_esxi) == (True, 30, False)
    assert options_from_dict({"storage": "x"}).direct_esxi is True     # old reports: new defaults


def test_no_thumbprint_means_no_direct_read():
    dst = FakeDst("lvmthin", FakeSSH(1))
    with pytest.raises(RuntimeError, match="can't be verified"):
        _host_pin(dst, "172.16.0.60", "")


def test_pool_without_zeroing_writes_every_block(monkeypatch):
    monkeypatch.setattr(FakeDst, "zeroing", False)
    dst, ssh, rep = run("lvmthin")
    assert "conv=sparse" not in ssh.started[0]


def test_rbd_is_staged_not_streamed():
    dst, ssh, rep = run("rbd")
    assert dst.allocs == [] and len(dst.imports) == 1


def test_tooltip_and_icons_are_safe(tmp_path, monkeypatch):
    from ferry.gui import icons            # neither module imports Qt widgets: CI runners have no libEGL
    from ferry.gui.textsafe import plain_tip

    assert "<img" not in plain_tip('<img src="x">') and "&lt;img" in plain_tip('<img src="x">')
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    icons.icon_path.cache_clear()
    p = icons.icon_path("ok", "#000000")
    assert str(tmp_path) in p.replace("/", __import__("os").sep) or str(tmp_path) in p


def test_system_proxy_is_bypassed(monkeypatch):
    import importlib

    import requests.utils

    import ferry

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert requests.utils.get_environ_proxies("https://172.16.0.44:8006/api2/json")      # the proxy would be used…
    importlib.reload(ferry)
    assert requests.utils.get_environ_proxies("https://172.16.0.44:8006/api2/json") == {}  # …Ferry bypasses it
    assert requests.utils.get_environ_proxies("https://pve1.example.org:8006/") == {}


def test_node_pull_never_skips_the_certificate_check_without_a_pin(monkeypatch):
    """Audit H3: a CA-verified connection has no pin, so curl must verify the certificate itself (no -k)."""
    monkeypatch.setattr(FakeSrc, "direct_read", lambda self, disk: None)
    _, ssh, _ = run("lvmthin", direct_esxi=False)
    pinned = ssh.started[0]
    assert " -k --pinnedpubkey sha256//vc " in pinned
    orig = FakeSrc.__init__

    def no_pin(self):
        orig(self)
        self.spki = None
    monkeypatch.setattr(FakeSrc, "__init__", no_pin)
    _, ssh, _ = run("lvmthin", direct_esxi=False)
    pull = ssh.started[0]
    assert "curl -sS --fail -K - " in pull and " -k " not in pull and "--pinnedpubkey" not in pull


def test_esx_ssh_asks_about_an_unknown_host_key_before_any_password(tmp_path, monkeypatch):
    """Audit H2: no accept-new on the real connection; the key is fetched with every login method off."""
    import base64

    from ferry.connectors import esxssh
    from ferry.trust import TrustError, accept

    kh = tmp_path / "known_hosts"
    monkeypatch.setattr(esxssh, "KNOWN_HOSTS", kh)
    monkeypatch.setattr("ferry.trust.known_hosts", lambda: kh)
    key = base64.b64encode(b"\x00\x00\x00\x07ssh-rsa fake key").decode()
    seen = []

    def fake_run(args, **kw):
        seen.append(args)
        scratch = next(a.split("=", 1)[1] for a in args if a.startswith("UserKnownHostsFile="))
        open(scratch, "w").write(f"10.0.0.5 ssh-rsa {key}\n")
        return type("R", (), {"returncode": 255, "stdout": b"", "stderr": b"Permission denied"})()
    monkeypatch.setattr(esxssh.subprocess, "run", fake_run)
    assert "StrictHostKeyChecking=yes" in esxssh.LEGACY_OPTS and "StrictHostKeyChecking=accept-new" not in esxssh.LEGACY_OPTS
    with pytest.raises(TrustError) as e:
        esxssh.check_host_key("10.0.0.5", 22)
    scan = seen[0]
    for off in ("BatchMode=yes", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no", "PubkeyAuthentication=no"):
        assert off in scan
    assert not kh.exists()                                   # nothing trusted until the user says so
    accept(e.value)
    esxssh.check_host_key("10.0.0.5", 22)                    # approved key: no question
    other = base64.b64encode(b"\x00\x00\x00\x07ssh-rsa other").decode()
    key = other
    with pytest.raises(TrustError) as e2:
        esxssh.check_host_key("10.0.0.5", 22)
    assert e2.value.changed


@pytest.mark.parametrize("boot,result", [("failed: VM is not running", "boot failed"),
                                         ("skipped: cancelled by user (VM left running)", "boot failed"),
                                         ("passed: guest agent responded", "success"), (None, "success")])
def test_failed_boot_test_is_not_reported_as_success(monkeypatch, tmp_path, boot, result):
    """Audit M5."""
    import ferry.migrate as m
    from ferry.preflight import PreflightResult

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    ep = type("E", (), {"name": "x"})()
    src = type("S", (), {"ep": ep, "platform": "vmware"})()
    dst = type("D", (), {"ep": ep, "platform": "proxmox", "node": "pve1"})()
    monkeypatch.setattr(m, "plan", lambda *a: (spec(), PreflightResult([])))

    def fake_run(s, d, sp, opt, ev, rep):
        rep.boot = boot
    monkeypatch.setattr(m, "_run_proxmox", fake_run)
    rep = m.run(src, dst, "vm", Options(storage="x"))
    assert rep.result == result
