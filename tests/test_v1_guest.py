"""1.0 alpha: hands-free step 1 with the guest's administrator sign-in."""
import json

import pytest

from ferry import fixer, guest
from ferry.events import Events
from test_v011 import WIN_CFG, FakePVE


class FakeGuest:
    made = 0

    def __init__(self, login):
        FakeGuest.made += 1
        self.login, self.how, self.pve = login, "HTTP with NTLM message encryption", FakeGuest.pve
        assert login.password == "S3cret!"                 # still there while the step runs

    def check(self):
        if self.pve.state != "running":
            raise RuntimeError("down")
        return "SCAN01 Microsoft Windows Server 2022 Standard"

    def shutdown(self):
        self.pve.state = "stopped"

    def install_tools(self):
        self.pve.drivers = "ok"
        self.pve.agent = True
        return 0


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(guest.time, "sleep", lambda s: None)
    monkeypatch.setattr(fixer.time, "sleep", lambda s: None)


def bare_vm():
    cfg = {k: v for k, v in WIN_CFG.items() if k not in ("scsi30", "ide2", "agent", "description")}
    cfg["description"] = "file server"
    return cfg


def test_auto_prepare_does_step_one_without_the_console(monkeypatch):
    from ferry import winopt

    pve = FakePVE(bare_vm(), agent=False, drivers="none")
    FakeGuest.pve, FakeGuest.made = pve, 0
    pend = [["ide2", "agent"]]
    pve.pending = lambda vmid: pend[0]

    def fake_prepare(dst, vmid, storage, prof, ev):
        dst.cfg.update({"ide2": "iso:iso/virtio-win.iso,media=cdrom", "scsi30": "NAS2:134/vm-134-disk-9.raw,size=1G",
                        "agent": "enabled=1", "description": dst.cfg["description"] + "\nferry-virtio-temp=scsi30;cd=ide2"})
    monkeypatch.setattr(winopt, "prepare_virtio", fake_prepare)
    start = pve.start

    def started(vmid):
        pend[0] = []
        start(vmid)
    pve.start = started
    login = guest.GuestLogin("172.16.0.75", "Administrator", "S3cret!")
    ev = Events()
    lines = []
    ev.log = lambda m, lvl="info": lines.append(m)
    msg = guest.auto_prepare(pve, 134, login, ev, guest_factory=FakeGuest)
    assert pve.state == "running" and pve.agent and "scsi30" in pve.cfg
    assert FakeGuest.made >= 2                               # signed in again after the restart
    assert "sata0" in pve.cfg and pve.cfg["net0"] == WIN_CFG["net0"]   # disks and network not switched yet
    assert "change that password" in msg
    assert "S3cret!" not in msg and "S3cret!" not in " ".join(lines) and "S3cret!" not in repr(login)



def test_job_auto_forgets_the_password_even_on_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    seen = {}

    def boom(dst, vmid, login, ev):
        seen["login"] = login
        raise RuntimeError("refused")
    monkeypatch.setattr(guest, "auto_prepare", boom)
    try:
        import ferry.gui.fixdialog as fd
    except ImportError:
        pytest.skip("Qt widgets not available here")

    class Ctx:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(fd, "_conn", lambda ep, node: Ctx())
    with pytest.raises(RuntimeError):
        fd.job_auto(None, "pve3", 130, "172.16.0.75", "Administrator", "S3cret!", None)
    assert seen["login"].password == ""
    assert not any("S3cret!" in p.read_text(errors="ignore") for p in tmp_path.rglob("*") if p.is_file())


def test_windows_guest_reports_and_installer_codes():
    class R:
        def __init__(self, out, code=0):
            self.std_out, self.std_err, self.status_code = out.encode(), b"", code

    class S:
        def __init__(self, outs):
            self.outs, self.ran = list(outs), []

        def run_ps(self, script):
            self.ran.append(script)
            return R(self.outs.pop(0))
    lg = guest.GuestLogin("10.0.0.5", "Administrator", "pw")
    g = guest.WindowsGuest(lg, session=S(["FERRYWHO=SRV1 Microsoft Windows Server 2019\r\n", "FERRYTOOLS=3010\r\n",
                                          "FERRYTOOLS=NOCD\r\n", "FERRYTOOLS=1603\r\n"]))
    assert g.check().startswith("SRV1")
    assert g.install_tools() == 3010
    assert "/quiet" in g.session.ran[1] and "virtio-win-guest-tools.exe" in g.session.ran[1]
    with pytest.raises(RuntimeError, match="full restart"):
        g.install_tools()
    with pytest.raises(RuntimeError, match="code 1603"):
        g.install_tools()


def test_find_guest_ip_reads_the_nodes_neighbour_table():
    class Dst:
        class ssh:  # noqa: N801
            @staticmethod
            def run(cmd, check=True, timeout=None):
                return type("R", (), {"stdout": "172.16.0.9 dev vmbr0 lladdr aa:bb:cc:dd:ee:ff STALE\n"
                                                "172.16.0.75 dev vmbr0 lladdr bc:24:11:35:a8:e0 REACHABLE\n"})()
    assert guest.find_guest_ip(Dst, {"net0": "e1000=BC:24:11:35:A8:E0,bridge=vmbr0"}) == "172.16.0.75"
    assert guest.find_guest_ip(Dst, {"net0": "e1000=00:00:00:00:00:01,bridge=vmbr0"}) is None
    assert json.dumps({"x": repr(guest.GuestLogin("h", "u", "topsecret"))}).count("topsecret") == 0


# ---- deep scan of the alpha: Fix this VM safety ---------------------------------------------------------------------
from test_v011 import opts  # noqa: E402


def test_apply_stops_when_the_vm_changed_since_the_preview(tmp_path, monkeypatch):
    """Audit H6: what is applied is what was previewed."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    seen = dict(WIN_CFG)
    pve.cfg["sata1"] = "NAS2:134/vm-134-disk-7.qcow2,size=500G"          # added after the user looked
    with pytest.raises(RuntimeError, match="changed since you looked.*sata1"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}), Events(), expected=seen)
    assert pve.state == "running" and pve.calls == []


def test_change_during_the_backup_stops_the_run_and_restarts_the_vm(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)

    def backup(vmid, storage, ev=None):
        pve.cfg["net0"] = "e1000=BC:24:11:AA:BB:CC,bridge=vmbr9"         # someone edits the VM meanwhile
        return "pbs:backup/vm/134/x"
    pve.backup = backup
    with pytest.raises(RuntimeError, match="changed by someone else.*net0.*started the VM again"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks"}, backup_storage="pbs"), Events(), expected=dict(WIN_CFG))
    assert pve.state == "running" and "sata0" in pve.cfg and "scsi0" not in pve.cfg


def test_start_failure_after_the_change_rolls_back(tmp_path, monkeypatch):
    """Audit M2."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    real_start, n = pve.start, [0]

    def start(vmid):
        n[0] += 1
        if n[0] == 1:
            raise RuntimeError("kvm: could not open disk")
        real_start(vmid)
    pve.start = start
    with pytest.raises(RuntimeError, match="didn't start with the new configuration.*previous configuration is back"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}), Events())
    assert pve.cfg["sata0"] == WIN_CFG["sata0"] and pve.cfg["net0"] == WIN_CFG["net0"] and pve.state == "running"


def test_windows_tweaks_run_after_the_switch_not_before_the_backup(tmp_path, monkeypatch):
    """Audit M1: the restore point and a rollback hold Windows as it was."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    order = []
    monkeypatch.setattr(fixer, "windows_tweaks", lambda *a, **k: order.append("tweaks") or {})
    pve.backup = lambda vmid, storage, ev=None: order.append("backup") or "pbs:backup/vm/134/x"
    real = pve.set_config

    def set_config(vmid, **kw):
        if "scsi0" in kw:
            order.append("switch")
        return real(vmid, **kw)
    pve.set_config = set_config
    fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}, backup_storage="pbs", tweaks=True), Events())
    assert order == ["backup", "switch", "tweaks"]


def test_cpu_and_agent_options_are_kept(tmp_path):
    """Audit M8."""
    cfg = dict(WIN_CFG, cpu="kvm64,flags=+aes;-pcid,hidden=1", agent="enabled=0,fstrim_cloned_disks=1,type=virtio")
    sets, _ = fixer.plan(cfg, opts(fixes={"cpu", "agent"}, cpu_type="x86-64-v2-AES"))
    assert sets["cpu"] == "x86-64-v2-AES,flags=+aes;-pcid,hidden=1"
    assert sets["agent"] == "enabled=1,fstrim_cloned_disks=1,type=virtio"


def test_saved_network_is_not_offered_to_another_cluster_or_vm(tmp_path, monkeypatch):
    """Audit M10."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    net = [{"mac": "BC-24-11-AA-BB-CC", "alias": "Ethernet", "dhcp": "Disabled", "gateways": [], "dns4": [], "dns6": [],
            "addresses": [{"ip": "10.0.0.5", "prefix": 24, "family": "IPv4"}], "category": ""}]
    d = fixer.data_dir() / "optimize"
    d.mkdir(parents=True)
    (d / "20261212T000000-vm134.json").write_text(json.dumps({"vm": "fileserver", "cluster": "172.16.0.44", "network": net}))

    class Dst:
        def __init__(self, host, name):
            self.ep = type("E", (), {"host": host})()
            self.name = name

        def config(self, vmid):
            return {"name": self.name}
    assert fixer.saved_network(134, Dst("172.16.0.44", "fileserver")) == net
    assert fixer.saved_network(134, Dst("10.9.9.9", "fileserver")) is None       # same VMID, other cluster
    assert fixer.saved_network(134, Dst("172.16.0.44", "new-vm")) is None        # VMID reused for another VM
