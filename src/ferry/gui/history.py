"""History page: every migration report Ferry has written."""

from __future__ import annotations

import json
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSplitter, QVBoxLayout, QWidget

from ..migrate import REPORT_DIR
from ..models import human
from .style import AMBER, GREEN, MUTED, RED
from .widgets import card, cell, checks_table, fill_checks, page_header, table

RESULT_COL = {"success": GREEN, "failed": RED, "aborted": AMBER, "cancelled": AMBER}


class HistoryPage(QWidget):
    def __init__(self):
        super().__init__()
        self.reports: list[dict] = []
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.reload)
        folder = QPushButton("Open reports folder")
        folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(REPORT_DIR))))
        btns = QWidget()
        bl = QHBoxLayout(btns)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.addWidget(folder)
        bl.addWidget(refresh)

        self.list = table(["When (UTC)", "VM", "From", "To", "Result", "New VM ID"], stretch_col=3)
        self.list.itemSelectionChanged.connect(self._show)

        self.detail_title = QLabel("Select a migration to see its details.")
        self.detail_title.setObjectName("sectiontitle")
        self.detail_sub = QLabel("")
        self.detail_sub.setObjectName("muted")
        self.detail_sub.setWordWrap(True)
        self.disks = table(["Disk", "Size", "Volume", "Size match", "Checksum", "Block compare", "Time"], stretch_col=2)
        self.checks = checks_table()
        d = QWidget()
        dl = QVBoxLayout(d)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.addWidget(self.detail_title)
        dl.addWidget(self.detail_sub)
        lbl1 = QLabel("Disk verification")
        lbl1.setObjectName("muted")
        dl.addWidget(lbl1)
        dl.addWidget(self.disks)
        lbl2 = QLabel("Pre-flight checks")
        lbl2.setObjectName("muted")
        dl.addWidget(lbl2)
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
                    cell(r.get("result", "").capitalize(), RESULT_COL.get(r.get("result"), MUTED), bold=True),
                    cell(r.get("vmid") or "—")]
            for c, it in enumerate(vals):
                t.setItem(i, c, it)

    def _show(self):
        rows = self.list.selectionModel().selectedRows()
        if not rows:
            return
        r = self.reports[self.list.item(rows[0].row(), 0).data(Qt.UserRole)]
        self.detail_title.setText(f"{r.get('vm')}  →  {r.get('destination')}")
        bits = [f"Result: {r.get('result')}", f"Boot test: {r.get('boot')}", f"Finished: {r.get('finished', '').replace('T', ' ')}"]
        if r.get("error"):
            bits.append(f"Error: {r['error']}")
        bits.append(f"Report file: {r['_path']}")
        self.detail_sub.setText("\n".join(bits))
        yn = lambda v: cell("—", MUTED) if v is None else (cell("✔ yes", GREEN) if v else cell("✘ NO", RED))  # noqa: E731
        self.disks.setRowCount(0)
        for d in r.get("disks", []):
            i = self.disks.rowCount()
            self.disks.insertRow(i)
            for c, it in enumerate([cell(d["label"], bold=True), cell(human(d["size"])), cell(d.get("volume") or "—"),
                                    yn(d.get("size_match")), yn(d.get("checksum_match")), yn(d.get("compare_identical")),
                                    cell(f"{d.get('seconds', 0):.0f} s")]):
                self.disks.setItem(i, c, it)
        self.disks.setMaximumHeight(46 + 36 * max(1, len(r.get("disks", []))))
        fill_checks(self.checks, [SimpleNamespace(**c) for c in r.get("preflight", [])])
