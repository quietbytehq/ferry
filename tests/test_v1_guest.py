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
