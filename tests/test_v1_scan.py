"""1.0 alpha deep scan: one test per hole that was closed."""
import os
import stat

import pytest


def test_host_and_user_cannot_smuggle_options_or_paths():
    from ferry.config import bad_endpoint

    assert bad_endpoint("172.16.0.44", "root@pam") is None
    assert bad_endpoint("pve1.lan", r"AKES\john smith") is None
    assert "can't start with '-'" in bad_endpoint("-oProxyCommand=id", "root")
    assert "can't start with '-'" in bad_endpoint("pve1", "-oProxyCommand=id")
    assert bad_endpoint("pve1 evil", "root") and bad_endpoint("pve1", "root\nx") and bad_endpoint("a@b", "root")


def test_curl_config_refuses_line_breaks():
    from ferry.migrate import _curl_config

    assert _curl_config("root", 'p"w\\') == 'user = "root:p\\"w\\\\"\n'
    with pytest.raises(ValueError):
        _curl_config("root", "pw\noutput = /etc/cron.d/x")


def test_unknown_windows_ids_get_no_virtio_preparation():
    from ferry.winopt import virtio_supported, windows_ostype

    for gid in ("windows9_64Guest", "windows2019srv_64Guest", "windows11_64Guest", "windows2022srvNext_64Guest"):
        assert virtio_supported(gid)
    for gid in ("winNTGuest", "windows31Guest", "otherWindows64Guest", "win98Guest", "windows7Server64Guest", ""):
        assert not virtio_supported(gid)
    assert windows_ostype("winNTGuest") == "other"


def test_esx_descriptor_cannot_point_outside_its_folder():
    from ferry.connectors.esxssh import _spec_from

    vmx = {"displayname": "evil", "guestos": "otherlinux", "memsize": "512", "scsi0.present": "true",
           "scsi0:0.present": "true", "scsi0:0.filename": "evil.vmdk", "scsi0:1.present": "true",
           "scsi0:1.filename": "ok.vmdk"}
    evil = ('createType="vmfs"\nRW 2048 VMFS "../../other-vm/secret-flat.vmdk"\nRW 2048 VMFS "/etc/shadow"\n')
    ok = 'createType="vmfs"\nRW 2048 VMFS "ok-flat.vmdk"\n'
    spec = _spec_from("/vmfs/volumes/ds1/evil/evil.vmx", vmx, {"ok-flat.vmdk": 1048576},
                      {"evil.vmdk": evil, "ok.vmdk": ok}, {}, "off")
    by = {d.source_path.rsplit("/", 1)[-1]: d for d in spec.disks}
    assert by["evil.vmdk"].extra["extents"] == []
    assert by["ok.vmdk"].extra["extents"] == ["/vmfs/volumes/ds1/evil/ok-flat.vmdk"]
    assert any("outside its own folder" in w for w in spec.warnings)


def test_xlsx_survives_odd_characters(tmp_path):
    from ferry import xlsx

    out = tmp_path / "x.xlsx"
    xlsx.write(out, 'Bad "Name" [x] & much longer than thirty-one', [["name"], ["bad\ud800name￾"], ['q"uote <&>'], ["=HYPERLINK(1)"]])
    import zipfile
    from xml.dom import minidom

    with zipfile.ZipFile(out) as z:
        for n in z.namelist():
            if n.endswith(".xml"):
                minidom.parseString(z.read(n))                 # every part is well-formed XML


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_new_files_are_private(tmp_path):
    import ferry  # noqa: F401  (sets the umask)

    p = tmp_path / "report.json"
    p.write_text("{}")
    d = tmp_path / "sub"
    d.mkdir()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(d.stat().st_mode) == 0o700


def test_ssh_offers_only_the_configured_identity(monkeypatch):
    from ferry import sshrun, trust

    seen = []
    client = type("C", (), {"get_transport": lambda self: type("T", (), {"set_keepalive": lambda s, n: None})()})
    monkeypatch.setattr(trust, "paramiko_client", lambda port: client())
    monkeypatch.setattr(trust, "connect_ssh", lambda client, host, port, **kw: seen.append(kw))
    sshrun.SSH("h", "root", password="pw")
    sshrun.SSH("h", "root", key="/tmp/some_key")
    sshrun.SSH("h", "root")
    assert [(k["look_for_keys"], k["allow_agent"]) for k in seen] == [(False, False), (False, False), (True, True)]


def test_winrm_over_http_never_sends_a_reusable_password(monkeypatch):
    import winrm

    from ferry.config import Endpoint
    from ferry.connectors import hyperv

    monkeypatch.setattr(Endpoint, "password", lambda self: "pw")
    made = []

    class S:
        def __init__(self, url, **kw):
            made.append((url, kw))
            raise RuntimeError("stop here")
    monkeypatch.setattr(winrm, "Session", S)
    ep = Endpoint(name="h", type="hyperv", host="10.0.0.9", user="admin", transport="credssp")
    with pytest.raises(ValueError, match="would expose the password"):
        hyperv.HyperVConnector(ep)
    ep.transport = "ntlm"
    with pytest.raises(RuntimeError, match="stop here"):
        hyperv.HyperVConnector(ep)
    assert made[0][0].startswith("http://") and made[0][1]["message_encryption"] == "always"


def test_stale_audit_answer_is_dropped(monkeypatch):
    try:
        from PySide6.QtWidgets import QApplication

        from ferry.gui import optimize
    except ImportError:
        pytest.skip("Qt widgets not available here")
    QApplication.instance() or QApplication([])
    jobs = []
    monkeypatch.setattr(optimize.workers, "start", lambda fn, ep, on_done=None, on_error=None: jobs.append(on_done))
    page = optimize.OptimizePage.__new__(optimize.OptimizePage)
    shown = []

    class Combo:
        name = "A"

        def currentData(self):
            return Combo.name
    stub = type("W", (), {"__getattr__": lambda self, n: (lambda *a, **k: None)})()
    page.src, page.endpoints, page._show = Combo(), {"A": 1, "B": 2}, lambda res: shown.append(res)
    for n in ("refresh", "export_btn", "queue_btn", "vm_table", "detail", "banner"):
        setattr(page, n, stub)
    page.isVisible = lambda: True
    page._run()
    Combo.name = "B"
    page._run()
    jobs[1]("B-result")
    jobs[0]("A-result")                      # the slow answer for A arrives last: it must not replace B
    assert shown == ["B-result"] and page._ran_for == "B"
