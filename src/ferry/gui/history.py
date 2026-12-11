"""History page: every migration report Ferry has written."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import (
    QCheckBox, QDialogButtonBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSplitter, QVBoxLayout, QWidget,
)
import time

from .. import config as cfg
from ..connectors import connect
from ..winopt import switch_to_virtio
from . import workers
from .widgets import Banner

from ..migrate import REPORT_DIR
from ..models import human
from .style import AMBER, GREEN, MUTED, RED
from .widgets import badge, card, cell, checks_table, fill_checks, page_header, set_icon, subhead, table

RESULT_COL = {"success": GREEN, "failed": RED, "aborted": AMBER, "cancelled": AMBER, "boot failed": AMBER}
RESULT_TONE = {"success": "ok", "failed": "fail", "aborted": "warn", "cancelled": "warn", "boot failed": "warn"}


def job_switch(ep, node, vmid, tweaks, remove_tools, events=None):
    with connect(ep) as c:
        c.set_node(node)
        return switch_to_virtio(c, int(vmid), events, tweaks=tweaks, remove_vmware_tools=remove_tools)


class VirtioDialog(QDialog):
    """Runs the VirtIO switch-over and shows its progress."""

    def __init__(self, parent, report: dict, ep, tweaks: bool = True, remove_tools: bool = True):
        super().__init__(parent)
        self.setWindowTitle(f"Switch {report['vm']} to VirtIO")
        self.setMinimumSize(620, 420)
        self.report, self.ok = report, False
        self.stage = QLabel("Starting…")
        self.stage.setObjectName("sectiontitle")
        bar = QProgressBar()
        bar.setRange(0, 0)
        self.bar = bar
        self.banner = Banner()
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.close_btn = QPushButton("Close")
        self.close_btn.setEnabled(False)
        self.close_btn.clicked.connect(self.accept)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.addWidget(self.stage)
        lay.addWidget(bar)
        lay.addWidget(self.banner)
        lay.addWidget(self.log, 1)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.close_btn)
        lay.addLayout(row)
        t = workers.start(job_switch, ep, report.get("node"), report["vmid"], tweaks, remove_tools,
                          on_done=self._done, on_error=self._err, with_events=True)
        t.signals.stage.connect(self._stage)
        t.signals.log.connect(lambda m, lvl: self.log.appendPlainText(
            f"{time.strftime('%H:%M:%S')}  {({'ok': '✔ ', 'warn': '! ', 'error': '✘ '}).get(lvl, '• ')}{m}"))

    def _stage(self, text):
        self.stage.setText(text)
        self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {text}")

    def _finish(self):
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.close_btn.setEnabled(True)

    def _done(self, msg):
        self.ok = True
        self.stage.setText("Done")
        self.banner.show_msg("ok", f"{msg}. The ISO is ejected and the temporary disk removed.")
        self._finish()

    def _err(self, e):
        self.stage.setText("Not switched")
        self.banner.show_msg("fail", e)
        self._finish()


class HistoryPage(QWidget):
    resume_requested = Signal(dict)

    def __init__(self):
        super().__init__()
        self.reports: list[dict] = []
        refresh = set_icon(QPushButton("Refresh"), "refresh")
        refresh.clicked.connect(self.reload)
        folder = set_icon(QPushButton("Reports folder"), "folder")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(REPORT_DIR))))
        self.virtio_btn = QPushButton("Switch to VirtIO…")
        self.virtio_btn.setObjectName("primary")
        set_icon(self.virtio_btn, "zap")
        self.virtio_btn.setEnabled(False)
        self.virtio_btn.setToolTip("For Windows VMs migrated to Proxmox with VirtIO preparation, after the guest tools are installed")
        self.virtio_btn.clicked.connect(self._switch)
        self.resume_btn = set_icon(QPushButton("Resume…"), "resume")
        self.resume_btn.setEnabled(False)
        self.resume_btn.setToolTip("Continue a failed migration from the disk that failed; finished disks are kept")
        self.resume_btn.clicked.connect(self._resume)
        btns = QWidget()
        bl = QHBoxLayout(btns)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(self.resume_btn)
        bl.addWidget(self.virtio_btn)
        bl.addWidget(folder)
        bl.addWidget(refresh)

        self.list = table(["When (UTC)", "VM", "From", "To", "Result", "New VM ID"], stretch_col=3)
        self.list.itemSelectionChanged.connect(self._show)

        self.detail_title = QLabel("Select a migration to see its details.")
        self.detail_title.setObjectName("sectiontitle")
        self.detail_sub = QLabel("")
        self.detail_sub.setObjectName("muted")
        self.detail_sub.setWordWrap(True)
        self.detail_sub.setTextInteractionFlags(Qt.TextSelectableByMouse)
        for lbl in (self.detail_title, self.detail_sub):
            lbl.setTextFormat(Qt.PlainText)  # VM names and paths come from other systems: never render them as HTML
        self.detail_banner = Banner()
        self.disks = table(["Disk", "Size", "Volume / file", "Size", "Copy hash", "Final disk", "Time"], stretch_col=2)
        self.checks = checks_table()
        d = QWidget()
        dl = QVBoxLayout(d)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(8)
        dl.addWidget(self.detail_title)
        dl.addWidget(self.detail_sub)
        dl.addWidget(self.detail_banner)
        dl.addSpacing(4)
        dl.addWidget(subhead("Disk verification"))
        dl.addWidget(self.disks)
        dl.addSpacing(4)
        dl.addWidget(subhead("Pre-flight checks"))
        dl.addWidget(self.checks, 1)

        split = QSplitter(Qt.Vertical)
        split.addWidget(card(self.list))
        split.addWidget(card(d))
        split.setSizes([260, 420])
        split.setHandleWidth(14)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 28, 32, 28)
        lay.setSpacing(16)
        lay.addWidget(page_header("History", "Every migration Ferry ran, with its checks and verification results.", btns))
        lay.addWidget(split, 1)
        self.reload()

    def reload(self):
        self.reports = []
        if REPORT_DIR.exists():
            for p in sorted(REPORT_DIR.glob("*.json"), reverse=True):
                try:
                    r = json.loads(p.read_text())
                    r["_path"] = str(p)
                    self.reports.append(r)
                except (OSError, ValueError):
                    continue
        t = self.list
        t.setRowCount(0)
        for i, r in enumerate(self.reports):
            t.insertRow(i)
            vals = [cell(r.get("started", "").replace("T", "  ").replace("+00:00", ""), data=i), cell(r.get("vm", ""), bold=True),
                    cell(r.get("source", "")), cell(r.get("destination", "")),
                    badge(r.get("result", "").capitalize(), RESULT_TONE.get(r.get("result"), "muted")),
                    cell(r.get("vmid") or "—")]
            for c, it in enumerate(vals):
                t.setItem(i, c, it)

    def _show(self):
        rows = self.list.selectionModel().selectedRows()
        if not rows:
            return
        r = self.reports[self.list.item(rows[0].row(), 0).data(Qt.UserRole)]
        self._cur = r
        self.virtio_btn.setEnabled(r.get("result") == "success" and r.get("virtio") == "prepared")
        self.resume_btn.setEnabled(bool(r.get("resumable")))
        self.detail_title.setText(f"{r.get('vm')}  →  {r.get('destination')}")
        meta = [f"From {r.get('source', '?')}"]
        if r.get("vmid"):
            meta.append(f"VM ID {r.get('vmid')}")
        if r.get("boot"):
            meta.append(f"boot test: {r.get('boot')}")
        if r.get("finished"):
            meta.append(f"finished {r.get('finished', '').replace('T', ' ').replace('+00:00', ' UTC')}")
        self.detail_sub.setText("  ·  ".join(meta) + f"\nReport: {r['_path']}")
        notes = []
        if r.get("resumable"):
            notes.append("Finished disks were kept: fix the cause, then click 'Resume…' to continue from the failed disk.")
        if r.get("virtio") == "prepared":
            notes.append("VirtIO drivers attached. Install virtio-win-guest-tools.exe from the CD in Windows, then click 'Switch to VirtIO…'.")
        elif r.get("virtio") == "switched":
            notes.append("Switched to VirtIO (VirtIO SCSI disks, VirtIO network).")
        if r.get("error"):
            self.detail_banner.show_msg("fail", r["error"] + ("\n" + " ".join(notes) if notes else ""))
        elif notes:
            self.detail_banner.show_msg("info", " ".join(notes))
        elif r.get("result") == "success":
            self.detail_banner.show_msg("ok", "Migrated and verified.")
        else:
            self.detail_banner.hide()
        yn = lambda v: cell("—", MUTED) if v is None else (badge("yes", "ok") if v else badge("NO", "fail"))  # noqa: E731
        self.disks.setRowCount(0)
        for d in r.get("disks", []):
            i = self.disks.rowCount()
            self.disks.insertRow(i)
            for c, it in enumerate([cell(d["label"], bold=True), cell(human(d["size"])), cell(d.get("volume") or "—"),
                                    yn(d.get("size_match")), yn(d.get("checksum_match")), yn(d.get("compare_identical")),
                                    cell(f"{d.get('seconds', 0):.0f} s")]):
                self.disks.setItem(i, c, it)
        self.disks.setMaximumHeight(46 + 40 * max(1, len(r.get("disks", []))))
        fill_checks(self.checks, [SimpleNamespace(**c) for c in r.get("preflight", [])])


    def _switch(self):
        r = getattr(self, "_cur", None)
        if not r:
            return
        eps = cfg.load()
        ep = eps.get(r.get("dest_endpoint", ""))
        if not ep:
            QMessageBox.warning(self, "Connection missing", f"The Proxmox connection '{r.get('dest_endpoint')}' no longer exists.")
            return
        ask = QDialog(self)
        ask.setWindowTitle("Switch to VirtIO")
        ask.setMinimumWidth(560)
        text = QLabel(
            f"<b>Switch VM {r['vmid']} ({r['vm']}) on {r.get('node')} to VirtIO?</b><br><br>"
            "Before you continue, the VM must be running and you must have run "
            "<b>virtio-win-guest-tools.exe</b> from the CD drive inside Windows.<br><br>"
            "Ferry checks the drivers through the guest agent, shuts Windows down, moves the disks to VirtIO SCSI and the "
            "network to VirtIO, then boots it. If Windows doesn't come back, the old settings are restored.")
        text.setWordWrap(True)
        cb_tweaks = QCheckBox("Also set High performance power plan and turn off hibernation / fast startup")
        cb_tweaks.setChecked(True)
        cb_tools = QCheckBox("Also uninstall VMware Tools")
        cb_tools.setChecked(True)
        note = QLabel("Newer VMware Tools versions sometimes refuse to uninstall outside VMware; Ferry then tells you "
                      "and you remove it by hand. Nothing else is affected.")
        note.setObjectName("muted")
        note.setWordWrap(True)
        bb = QDialogButtonBox(QDialogButtonBox.Cancel)
        go = bb.addButton("Switch to VirtIO", QDialogButtonBox.AcceptRole)
        go.setObjectName("primary")
        bb.accepted.connect(ask.accept)
        bb.rejected.connect(ask.reject)
        al = QVBoxLayout(ask)
        al.setContentsMargins(22, 20, 22, 16)
        al.setSpacing(10)
        for wdg in (text, cb_tweaks, cb_tools, note, bb):
            al.addWidget(wdg)
        if ask.exec() != QDialog.Accepted:
            return
        dlg = VirtioDialog(self, r, ep, cb_tweaks.isChecked(), cb_tools.isChecked())
        dlg.exec()
        if dlg.ok:
            r["virtio"] = "switched"
            data = {k: v for k, v in r.items() if not k.startswith("_")}
            try:
                Path(r["_path"]).write_text(json.dumps(data, indent=2))
            except OSError:
                pass
            self.reload()


    def _resume(self):
        r = getattr(self, "_cur", None)
        if r and r.get("resumable"):
            self.resume_requested.emit(r)

    def mark_resumed(self, r: dict) -> None:
        """The original failed report is resumed once; the new run gets its own report."""
        r["resumable"] = False
        r["resumed"] = True
        data = {k: v for k, v in r.items() if not k.startswith("_")}
        try:
            Path(r["_path"]).write_text(json.dumps(data, indent=2))
        except (OSError, KeyError):
            pass
        self.reload()
