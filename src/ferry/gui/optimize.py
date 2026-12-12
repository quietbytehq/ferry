"""Optimize page: a read-only performance audit of the VMs already on a Proxmox cluster."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSplitter, QTextBrowser,
    QVBoxLayout, QWidget,
)

from .. import config as cfg
from ..audit import BAD, FIXES, INFO, OK, WARN, VMAudit, audit_cluster
from ..connectors import connect
from . import workers
from html import escape

from .icons import icon, icon_path
from .textsafe import plain_tip
from .style import AMBER, BLUE, FAINT, GREEN, MUTED, RED
from .widgets import Banner, EmptyState, badge, card, cell, page_header, set_icon, subhead, table

ICONS = {OK: ("ok", GREEN), INFO: ("info", BLUE), WARN: ("warn", AMBER), BAD: ("fail", RED)}


def job_audit(ep):
    with connect(ep) as c:
        vms, nodes = c.audit_data()
    audits, load = audit_cluster(vms, nodes)
    return audits, load, nodes


class OptimizePage(QWidget):
    audited = Signal()                      # fresh results are on the page (the home page shows the numbers)

    def __init__(self):
        super().__init__()
        self.summary: dict | None = None
        self.endpoints: dict[str, cfg.Endpoint] = {}
        self.audits: list[VMAudit] = []
        self.load: dict = {}
        self.nodes: dict = {}
        self.current = None

        self.src = QComboBox()
        self.src.setMinimumWidth(170)
        self.src.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.src.setMinimumContentsLength(18)
        self.src.currentIndexChanged.connect(lambda *_: self._run())
        self.refresh = set_icon(QPushButton("Audit again"), "refresh")
        self.refresh.clicked.connect(self._run)
        self.export_btn = set_icon(QPushButton("Export…"), "folder")
        self.export_btn.setToolTip("Save the audit as an Excel workbook: a sheet of VMs, one of findings and one of hosts")
        self.export_btn.clicked.connect(self._export)
        self.export_btn.setEnabled(False)
        self.queue_btn = set_icon(QPushButton("Fix several VMs…"), "zap")
        self.queue_btn.setToolTip("Tick several VMs and let Ferry make the default changes one VM after another. "
                                  "Nothing changes until you tick, start and confirm.")
        self.queue_btn.clicked.connect(self._queue)
        self.queue_btn.setEnabled(False)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search VMs…")
        self.search.addAction(icon("search", "#97A3AF", 16), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(140)
        self.search.textChanged.connect(self._filter)
        top = QHBoxLayout()
        lbl = QLabel("Cluster")
        lbl.setObjectName("muted")
        top.addWidget(lbl)
        top.addWidget(self.src)
        top.addWidget(self.refresh)
        top.addWidget(self.export_btn)
        top.addWidget(self.queue_btn)
        top.addStretch()
        top.addWidget(self.search)

        self.banner = Banner()
        self.hosts = QLabel()
        self.hosts.setObjectName("hint")
        self.hosts.setWordWrap(True)
        self.hosts.setTextFormat(Qt.PlainText)
        self.vm_table = table(["VM", "Node / ID", "OS", "State", "Verdict", "Issues"], stretch_col=5)
        self.vm_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.vm_table.itemSelectionChanged.connect(self._selected)

        self.detail_title = QLabel("")
        self.detail_title.setObjectName("sectiontitle")
        self.detail_title.setTextFormat(Qt.PlainText)
        self.findings = QTextBrowser()
        self.findings.setObjectName("report")
        self.findings.setOpenLinks(False)
        self.fix_lbl = QLabel("")
        self.fix_lbl.setWordWrap(True)
        self.fix_lbl.setTextFormat(Qt.PlainText)
        self.fix_note = QLabel("Nothing changes until you click Fix and confirm. Ferry shows every setting it will "
                               "change first.")
        self.fix_note.setObjectName("hint")
        self.fix_note.setWordWrap(True)
        self.fix_btn = QPushButton("Fix this VM…")
        self.fix_btn.setObjectName("primary")
        set_icon(self.fix_btn, "zap")
        self.fix_btn.clicked.connect(self._fix)

        detail = QWidget()
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(8)
        dl.addWidget(self.detail_title)
        row = QHBoxLayout()
        row.setSpacing(16)
        row.addWidget(self.findings, 3)
        side = QVBoxLayout()
        side.setSpacing(8)
        side.addWidget(subhead("Recommended changes"))
        side.addWidget(self.fix_lbl)
        side.addStretch()
        side.addWidget(self.fix_note)
        side.addWidget(self.fix_btn, 0, Qt.AlignRight)
        row.addLayout(side, 2)
        dl.addLayout(row, 1)
        self.detail = detail
        detail.hide()

        split = QSplitter(Qt.Vertical)
        split.addWidget(self.vm_table)
        split.addWidget(detail)
        split.setSizes([250, 420])
        split.setChildrenCollapsible(False)

        self.empty = EmptyState("zap", "No Proxmox cluster yet",
                                "Add your Proxmox cluster on the Connections page. Ferry then reads every VM's settings and "
                                "shows what slows it down. Nothing is changed.")
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(top)
        lay.addWidget(self.banner)
        lay.addWidget(self.hosts)
        lay.addWidget(split, 1)
        lay.addWidget(self.empty, 1)
        self.body = w

        root = QVBoxLayout(self)
        root.setContentsMargins(34, 28, 34, 24)
        root.setSpacing(16)
        root.addWidget(page_header("Optimize VMs", "A read-only check of every VM on your Proxmox cluster: what slows it "
                                                   "down and what to change."))
        root.addWidget(card(w), 1)
        self._ran_for = None

    # -------------------------------------------------------------- data
    def set_endpoints(self, endpoints: dict[str, cfg.Endpoint]):
        self.endpoints = endpoints
        cur = self.src.currentData()
        self.src.blockSignals(True)
        self.src.clear()
        for ep in sorted(endpoints.values(), key=lambda e: e.name):
            if ep.type == "proxmox":
                self.src.addItem(ep.name, ep.name)
        i = self.src.findData(cur)
        self.src.setCurrentIndex(i if i >= 0 else 0)
        self.src.blockSignals(False)
        has = self.src.count() > 0
        self.empty.setVisible(not has)
        for wdg in (self.vm_table, self.detail, self.hosts, self.refresh, self.export_btn, self.queue_btn, self.search,
                    self.src):
            wdg.setVisible(has and wdg is not self.detail)
        if not has:
            self.banner.hide()

    def showEvent(self, e):  # audit when the page is first opened, not at start-up
        super().showEvent(e)
        if self.src.count() and self._ran_for != self.src.currentData():
            self._run()

    def _run(self):
        name = self.src.currentData()
        if not name or not self.isVisible():
            return
        self._gen = getattr(self, "_gen", 0) + 1      # only the newest request may show its answer (audit H4)
        gen = self._gen
        self.refresh.setEnabled(False)
        self.export_btn.setEnabled(False)
        self.queue_btn.setEnabled(False)
        self.vm_table.setRowCount(0)
        self.detail.hide()
        self.banner.show_msg("info", f"Reading the settings of every VM on {name}… (read-only)")
        def done(res):
            if gen != self._gen:
                return                                 # the user switched cluster or asked again meanwhile
            self._ran_for = name                       # the cluster these results belong to, used by Fix this VM
            self._show(res)

        workers.start(job_audit, self.endpoints[name], on_done=done,
                      on_error=lambda e: self._error(e) if gen == self._gen else None)

    def _error(self, e):
        self.refresh.setEnabled(True)
        self.banner.show_msg("fail", f"Could not read the cluster. {e}")

    def _show(self, res):
        self.audits, self.load, self.nodes = res
        self.refresh.setEnabled(True)
        self.export_btn.setEnabled(bool(self.audits))
        from .fixqueue import candidates

        self.queue_btn.setEnabled(bool(candidates(self.audits)))
        self.summary = {"cluster": self._ran_for, "vms": len(self.audits),
                        "need": sum(1 for a in self.audits if a.tone == "fail"),
                        "could": sum(1 for a in self.audits if a.tone == "warn")}
        self.audited.emit()
        t = self.vm_table
        t.setRowCount(0)
        for i, a in enumerate(self.audits):
            t.insertRow(i)
            nb, nw = a.count(BAD), a.count(WARN)
            issues = ", ".join(x for x in (f"{nb} problem{'s' * (nb > 1)}" if nb else "",
                                           f"{nw} warning{'s' * (nw > 1)}" if nw else "") if x) or "none"
            row = [cell(a.name, data=i, bold=True), cell(f"{a.node} / {a.vmid}"),
                   cell({"Windows (legacy)": "Windows (old)"}.get(a.os, a.os)),
                   cell("running" if a.state == "running" else a.state, None if a.state == "running" else MUTED),
                   badge(a.verdict, a.tone), cell(issues, RED if nb else (None if nw else MUTED))]
            for c, it in enumerate(row):
                t.setItem(i, c, it)
        win = [a for a in self.audits if a.os == "Windows"]
        need = sum(1 for a in self.audits if a.tone == "fail")
        could = sum(1 for a in self.audits if a.tone == "warn")
        self.banner.show_msg("warn" if need else ("info" if could else "ok"),
                             f"{len(self.audits)} VMs ({len(win)} Windows): {need} need work, {could} could be better. "
                             "Select a VM to see why. Nothing has been changed.")
        parts = []
        for n, (used, th) in sorted(self.load.items()):
            r = used / th if th else 0
            parts.append(f"{n} {used}/{th} ({r:.1f}×{', busy' if r > 1.5 else ''}{', overloaded' if r > 3 else ''})")
        self.hosts.setText("Running vCPUs / host threads:   " + "   ·   ".join(parts))
        self._filter(self.search.text())
        if self.audits:
            t.selectRow(0)

    def _filter(self, text):
        text = text.lower().strip()
        for r in range(self.vm_table.rowCount()):
            self.vm_table.setRowHidden(r, bool(text) and text not in self.vm_table.item(r, 0).text().lower())

    def _selected(self):
        rows = self.vm_table.selectionModel().selectedRows()
        if not rows:
            self.detail.hide()
            return
        a = self.audits[self.vm_table.item(rows[0].row(), 0).data(Qt.UserRole)]
        self.current = a
        from ..fixer import network_to_retry

        net = network_to_retry(a.vmid)          # saved settings in a local log; the dialog checks Windows itself
        self.fix_btn.setEnabled(bool(a.fixes or net))
        self.detail.show()
        self.detail_title.setText(f"{a.name}  ·  VM {a.vmid} on {a.node}  ·  {a.os}  ·  {a.verdict}")
        order = {BAD: 0, WARN: 1, INFO: 2, OK: 3}
        rows = []
        for f in sorted(a.findings, key=lambda f: order.get(f.status, 9)):
            name, col = ICONS.get(f.status, ICONS[INFO])
            adv = f'<br><span style="color:{MUTED}">{escape(f.advice)}</span>' if f.advice else ""
            rows.append(f'<tr><td valign="top" style="padding:7px 10px 7px 2px"><img src="{icon_path(name, col, 2.2)}" '
                        f'width="17" height="17"></td><td style="padding:6px 0"><b>{escape(f.setting)}</b>'
                        f'<span style="color:{FAINT}"> · </span>{escape(f.now)}{adv}</td></tr>')
        self.findings.setHtml(f'<table cellspacing="0" width="100%">{"".join(rows)}</table>')
        self.findings.verticalScrollBar().setValue(0)
        if a.os == "Windows (legacy)":
            self.fix_lbl.setText("None. This Windows version has no current VirtIO drivers, so it stays on IDE/SATA and "
                                 "an emulated network card.")
        elif a.fixes:
            self.fix_lbl.setText("\n".join(f"•  {FIXES[x][0]}" + ("" if FIXES[x][1] else "   (optional: can trigger Windows "
                                                                                   "re-activation or affect per-socket licences)"
                                                                if a.os == "Windows" and x in ("cpu", "sockets") else "")
                                           for x in a.fixes))
        else:
            self.fix_lbl.setText("Nothing to change.")
        if net:
            from ..netkeep import describe

            self.fix_lbl.setText(self.fix_lbl.text() + "\n\nFerry saved this VM's network settings earlier ("
                                 + describe(net) + "). Fix this VM… checks that Windows still has them and can put "
                                 "them back.")

    def _fix(self):
        a = getattr(self, "current", None)
        from ..fixer import network_to_retry

        if not a or not (a.fixes or network_to_retry(a.vmid)):
            return
        from .fixdialog import FixDialog

        all_avx2 = bool(self.nodes) and all("avx2" in str(n.get("flags", "")).split() for n in self.nodes.values())
        d = FixDialog(self, self.endpoints[self._ran_for], a, all_avx2)
        changed = []
        d.changed.connect(lambda: changed.append(1))
        d.exec()
        if changed:
            self._run()

    def _queue(self):
        if not self.audits or self._ran_for not in self.endpoints:
            return
        from .fixqueue import FixQueueDialog

        d = FixQueueDialog(self, self.endpoints[self._ran_for], self.audits)
        changed = []
        d.changed.connect(lambda: changed.append(1))
        d.exec()
        if changed:
            self._run()

    def _export(self):
        if not self.audits:
            return
        from .. import xlsx
        from ..audit import DETAIL_WIDTHS, SUMMARY_WIDTHS, export_rows

        name = f"ferry-audit-{self.src.currentData()}.xlsx".replace(" ", "-")
        path, _ = QFileDialog.getSaveFileName(self, "Export the audit", name, "Excel workbook (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        summ, det, host = export_rows(self.audits, self.load)
        try:
            xlsx.write_book(path, [("VMs", summ, SUMMARY_WIDTHS, (0,)), ("Findings", det, DETAIL_WIDTHS, (0,)),
                                   ("Hosts", host, [10, 14, 22, 8, 12], (0,))])
            self.banner.show_msg("ok", f"Saved the audit of {len(self.audits)} VMs to {path}")
        except (OSError, ValueError) as e:
            self.banner.show_msg("fail", f"Could not save the file. {e}")
