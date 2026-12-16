"""v0.10: batch queue, scheduling, inventory export, source filter."""

import os
from types import SimpleNamespace as NS

import pytest

from ferry import inventory, xlsx
from ferry.models import Disk, Firmware, OSFamily, VMSpec
from ferry.preflight import Check, PreflightResult


def vm(name, state="off", gid="ubuntu64Guest", snaps=False, size=40):
    fam = OSFamily.WINDOWS if "win" in gid else OSFamily.LINUX
    return VMSpec(name, "vmware", 2, 1, 4096, Firmware.BIOS, fam, gid, state, snaps, [Disk("Hard disk 1", size << 30, (size // 2) << 30, "x")])


def test_inventory_rows_and_readiness():
    r = inventory.rows([vm("b", "on"), vm("a"), vm("c", snaps=True), vm("old", gid="winNetStandardGuest")])
    assert [x[0] for x in r[1:5]] == ["a", "b", "c", "old"]
    by = {x[0]: x for x in r}
    assert by["a"][10] == "Ready" and by["b"][10] == "Ready after shutdown" and by["c"][10] == "Not ready"
    assert "IDE" in by["old"][11]
    assert r[-1][0] == "Total: 4 VMs" and r[-1][7] == 160.0


def test_xlsx_is_valid_and_keeps_formulas_as_text(tmp_path):
    import zipfile
    from xml.dom import minidom

    p = tmp_path / "t.xlsx"
    xlsx.write(p, "Inv", [["VM", "GiB"], ["=HYPERLINK(\"http://x\")\x01<&>", 40.5], ["@cmd", 3]], [20, 8])
    with zipfile.ZipFile(p) as z:
        for n in z.namelist():
            minidom.parseString(z.read(n))                       # every part is well-formed XML
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
    assert 't="inlineStr"' in sheet and "<f>" not in sheet        # text cells, never formulas
    assert "=HYPERLINK(&quot;http://x&quot;)&lt;&amp;&gt;" in sheet.replace('"', "&quot;") or "=HYPERLINK(" in sheet
    assert "\x01" not in sheet and "<v>40.5</v>" in sheet


@pytest.fixture
def page(tmp_path, monkeypatch):
    try:                                                          # CI runners have no libEGL: runs on desktops only
        import PySide6.QtWidgets  # noqa: F401
    except ImportError as e:                                      # (importorskip no longer skips on a failing import)
        pytest.skip(f"Qt widgets not available: {e}")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from PySide6.QtWidgets import QApplication, QMessageBox

    from ferry.config import Endpoint
    from ferry.gui import migrate_page, workers

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(workers, "start", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.Yes)
    p = migrate_page.MigratePage()
    eps = {"vc": Endpoint(name="vc", type="vmware", host="h", user="u"), "px": Endpoint(name="px", type="proxmox", host="h", user="u"),
           "hv": Endpoint(name="hv", type="hyperv", host="h", user="u")}
    p.set_endpoints(eps)
    p._app = app
    return p


def test_sources_are_only_platforms_ferry_can_migrate_from(page):
    # VMware, and since 1.0 alpha 3 Proxmox (its VMs go to Hyper-V); Hyper-V is not a source
    assert [page.src_combo.itemData(i) for i in range(page.src_combo.count())] == ["vc", "px"]
    assert {page.dst_combo.itemData(i) for i in range(page.dst_combo.count())} == {"px", "hv"}


def _select(page, rows):
    from PySide6.QtCore import QItemSelectionModel

    page.vm_table.clearSelection()
    for r in rows:
        page.vm_table.selectionModel().select(page.vm_table.model().index(r, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)


def _rep(name, result, error=""):
    return NS(vm=name, result=result, error=error, vmid=100, boot="ok", virtio=None, path="/x.json",
              disks=[NS(label="Hard disk 1", size=40 << 30, volume="v", size_match=True, checksum_match=True, compare_identical=True, seconds=120)])


def test_batch_runs_in_order_and_continues_after_a_failure(page):
    from PySide6.QtTest import QTest

    page._show_vms([vm("a"), vm("b"), vm("c"), vm("d")])
    _select(page, [0, 1, 2, 3])
    assert [v.name for v in page.batch] == ["a", "b", "c", "d"] and page._is_batch()
    assert page._options().new_name is None
    ok = PreflightResult([Check("x", "ok", "")])
    bad = PreflightResult([Check("No snapshots", "fail", "has snapshots")])
    page._batch_checks_done(([("a", vm("a"), ok), ("b", vm("b"), ok), ("c", vm("c"), bad), ("d", vm("d"), ok)], 10 << 30))
    assert page.batch_ok == ["a", "b", "d"] and page.checks_passed
    assert page.check_table.item(0, 1).text() == "Space for the whole batch"       # 3 x 44 GiB > 10 GiB free
    launched = []
    page._launch = lambda s, d, name, opt, line, keep_log=False: launched.append(name)
    page._dest_type = "proxmox"
    assert page._start() and launched == ["a"] and page.running
    page._migrate_done(_rep("a", "success"))
    QTest.qWait(500)
    assert launched == ["a", "b"]
    page._migrate_done(_rep("b", "failed", "disk mismatch"))                        # a failure does not stop the batch
    QTest.qWait(500)
    assert launched == ["a", "b", "d"]
    page._migrate_done(_rep("d", "success"))
    assert not page.running and [r[:2] for r in page.results] == [("a", "success"), ("b", "failed"), ("d", "success")]
    assert [page.batch_table.item(r, 1).text() for r in range(3)] == ["migrated", "failed", "migrated"]


def test_stopping_a_batch_skips_the_rest(page):
    from PySide6.QtTest import QTest

    page._show_vms([vm("a"), vm("b"), vm("c")])
    _select(page, [0, 1, 2])
    ok = PreflightResult([Check("x", "ok", "")])
    page._batch_checks_done(([(n, vm(n), ok) for n in "abc"], None))
    launched = []
    page._launch = lambda s, d, name, opt, line, keep_log=False: launched.append(name)
    page._dest_type = "proxmox"
    page._start()
    page._migrate_done(_rep("a", "cancelled"))
    QTest.qWait(500)
    assert launched == ["a"] and not page.running
    assert [r[:2] for r in page.results] == [("a", "cancelled"), ("b", "not started"), ("c", "not started")]


def test_single_vm_and_scheduled_start(page):
    from PySide6.QtCore import QDateTime

    page._show_vms([vm("a"), vm("b")])
    _select(page, [1])
    assert not page._is_batch() and page.spec.name == "b"
    page.checks_passed = True
    launched = []
    page._launch = lambda s, d, name, opt, line, keep_log=False: launched.append(name)
    page._dest_type = "proxmox"
    page.later.setChecked(True)
    page.when.setDateTime(QDateTime.currentDateTime().addSecs(3600))
    assert page._start() and launched == [] and page.running and page._wait_until is not None
    assert "Scheduled" in page.stage_lbl.text()
    page._wait_until = QDateTime.currentDateTime().addSecs(-1)                       # the time has come
    page._tick_wait()
    assert launched == ["b"]
    page._migrate_done(_rep("b", "success"))
    assert not page.running
    # cancelling while waiting starts nothing
    page.checks_passed = True
    page.when.setDateTime(QDateTime.currentDateTime().addSecs(3600))
    page._start()
    page._cancel()
    assert launched == ["b"] and not page.running and page._wait_until is None


def test_windows_options_reach_the_engine_from_the_checks_page(page):
    """Audit H5: _options() runs while the Destination page is off screen; ticked options must still be on."""
    import dataclasses

    w = dataclasses.replace(vm("win", gid="windows2019srv_64Guest"), firmware=Firmware.UEFI)
    page._show_vms([w])
    _select(page, [0])
    page._apply_dest_type("proxmox")
    page.win_on.setChecked(True)
    page.win_virtio.setChecked(True)
    page.win_tpm.setChecked(True)
    page.checksum.setChecked(True)
    page.stack.setCurrentIndex(page.stack.count() - 1)          # Checks / Migrate page showing, Destination not
    opt = page._options()
    assert opt.win and opt.win.prepare_virtio and opt.win.add_tpm and opt.checksum
    page._apply_dest_type("hyperv")                                # options that don't apply stay off
    opt = page._options()
    assert opt.win is None and not opt.checksum


def test_fix_dialog_enables_apply_when_drivers_appear_while_waiting(page):
    """0.11.3 bug: after waiting for the drivers, the refresh that saw them crashed and Apply stayed grey."""
    import json
    from pathlib import Path

    from ferry.audit import audit_cluster
    from ferry.config import Endpoint
    from ferry.gui import fixdialog

    d = json.loads((Path(__file__).parent / "audit_fixture.json").read_text())
    a = next(x for x in audit_cluster(d["vms"], d["nodes"])[0] if x.fixes and "disks" in x.fixes)
    cfg = next(v["cfg"] for v in d["vms"] if v["vmid"] == a.vmid)
    orig = fixdialog.workers.start
    fixdialog.workers.start = lambda *x, **k: None
    try:
        dlg = fixdialog.FixDialog(None, Endpoint(name="c", type="proxmox", host="h", user="root@pam"), a, False)
        base = {"cfg": cfg, "status": "running", "node": "pve3", "backups": [], "pending": [], "prepared": True}
        dlg._inspected(dict(base, agent=False, drivers=None))
        assert dlg.poll.isActive() and not dlg.apply_btn.isEnabled()
        dlg._polled(dict(base, agent=True, drivers=True))
        assert dlg.apply_btn.isEnabled() and not dlg.poll.isActive()
    finally:
        fixdialog.workers.start = orig
