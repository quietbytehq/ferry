"""The Optimize page's queue: the default fixes on several VMs, one after another.

Read-only until the user ticks VMs, presses the button and confirms a dialog that names every VM and its node.
The queue never does the driver step and never makes an optional change: a VM that isn't proven ready is left out
and says why.
"""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from ..audit import FIXES, VMAudit
from ..connectors import connect
from ..events import Cancelled
from ..fixer import apply_fixes, inspect, latest_report, queue_entry, write_queue_report
from ..legal import DISCLAIMER, SHORT
from . import workers
from .fixdialog import open_file
from .textsafe import plain_tip
from .widgets import Banner, badge, cell, set_icon, subhead, table


def candidates(audits: list[VMAudit]) -> list[VMAudit]:
    """VMs with at least one change that 'Fix this VM' ticks by default."""
    return [a for a in audits if any(FIXES.get(f, ("", False))[1] for f in a.fixes)]


def job_queue_read(ep, items, events=None):
    """Read-only facts of several VMs over one connection: {vmid: info, or {"error": text}}."""
    from ..trust import TrustError

    out = {}
    with connect(ep) as c:
        for i, (node, vmid) in enumerate(items):
            if events:
                events.check_cancel()
                events.stage(f"Reading VM {vmid} on {node} ({i + 1} of {len(items)})")
            try:
                c.set_node(node)
                out[vmid] = inspect(c, vmid)
            except (TrustError, Cancelled):
                raise
            except Exception as e:  # noqa: BLE001  (one unreadable VM must not hide the others)
                out[vmid] = {"error": f"{type(e).__name__}: {e}"[:300]}
    return out


def job_queue_fix(ep, node, vmid, name, opt, expected, events=None):
    """One VM of the queue. A failure comes back as that run's record, so the queue can report it and decide."""
    from ..trust import TrustError

    try:
        c = connect(ep)
        c.set_node(node)
        with c:
            return apply_fixes(c, vmid, opt, events, expected=expected)
    except (TrustError, Cancelled):
        raise
    except Exception as e:  # noqa: BLE001
        rep, _ = latest_report(vmid)
        if not rep or str(rep.get("error")) != str(e):          # stopped before a log was written
            rep = {"vm": name, "vmid": vmid, "node": node, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
        rep["result"], rep["error"] = "failed", str(e)
        return rep


class FixQueueDialog(QDialog):
    changed = Signal()

    def __init__(self, parent, ep, audits: list[VMAudit]):
        super().__init__(parent)
        self.ep, self.audits = ep, candidates(audits)
        self.infos: dict = {}
        self.entries: dict = {}
        self.reps: list[dict] = []
        self.queue: list[VMAudit] = []
        self.busy, self._stop, self._report = False, False, ""
        self.setWindowTitle("Fix several VMs")
        self.setMinimumSize(860, 640)

        title = QLabel("Fix several VMs, one after another")
        title.setObjectName("sectiontitle")
        hint = QLabel("Tick the VMs to change. For each one Ferry makes the changes that 'Fix this VM' ticks by default, "
                      "and only when everything they need is proven right now. Each VM is shut down, changed, started "
                      "and checked before the next one begins. The driver step and the optional changes (CPU type, "
                      "sockets) stay in 'Fix this VM'.")
        hint.setObjectName("hint")
        hint.setWordWrap(True)
        self.banner = Banner()

        self.table = table(["VM", "Node / ID", "Changes", "Status"], stretch_col=3)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.itemSelectionChanged.connect(self._show_detail)
        self.table.itemChanged.connect(self._ticked)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setObjectName("log")
        self.detail.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.detail.setMaximumHeight(150)
        self.detail.setPlaceholderText("Select a VM to see exactly what Ferry will tell Proxmox.")

        self.backup = QCheckBox("Back up each VM first to")
        self.backup_to = QComboBox()
        self.backup_to.setEnabled(False)
        self.backup.toggled.connect(self.backup_to.setEnabled)
        self.backup.toggled.connect(self._rebuild)
        self.backup_to.currentIndexChanged.connect(self._rebuild)
        self.backup_hint = QLabel("")
        self.backup_hint.setObjectName("hint")
        brow = QHBoxLayout()
        brow.addWidget(self.backup)
        brow.addWidget(self.backup_to, 1)
        brow.addWidget(self.backup_hint, 2)
        self.keep_ip = QCheckBox("Windows: keep static IP settings across the network card change")
        self.keep_ip.setChecked(True)
        self.tweaks = QCheckBox("Windows: High performance power plan, hibernation and fast startup off")
        self.tweaks.setChecked(True)
        self.halt = QCheckBox("Stop the queue when a VM fails")
        self.halt.setChecked(True)
        self.halt.setToolTip("A failed VM is put back as it was. With this ticked the VMs after it are not started, so "
                             "you can look at what happened first.")
        for w in (self.keep_ip, self.tweaks):
            w.toggled.connect(self._rebuild)
        self.options = QWidget()
        ol = QVBoxLayout(self.options)
        ol.setContentsMargins(0, 0, 0, 0)
        ol.setSpacing(6)
        ol.addWidget(subhead("For every VM in the queue"))
        ol.addLayout(brow)
        for w in (self.keep_ip, self.tweaks, self.halt):
            ol.addWidget(w)

        self.stage = QLabel("")
        self.stage.setObjectName("sectiontitle")
        self.stage.setTextFormat(Qt.PlainText)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setObjectName("log")
        self.run_view = QWidget()
        rl = QVBoxLayout(self.run_view)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.stage)
        rl.addWidget(self.bar)
        rl.addWidget(self.log, 1)
        self.run_view.hide()

        self.all_btn = QPushButton("Tick all that are ready")
        self.all_btn.clicked.connect(self._tick_all)
        self.report_btn = set_icon(QPushButton("Open report"), "folder")
        self.report_btn.clicked.connect(self._open_report)
        self.report_btn.hide()
        self.save_btn = QPushButton("Save report…")
        self.save_btn.clicked.connect(self._save_report)
        self.save_btn.hide()
        self.stop_btn = QPushButton("Stop after this VM")
        self.stop_btn.setToolTip("The VM being changed now is finished properly; the rest of the queue is not started.")
        self.stop_btn.clicked.connect(self._ask_stop)
        self.stop_btn.hide()
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        self.go_btn = QPushButton("Fix 0 VMs…")
        self.go_btn.setObjectName("primary")
        set_icon(self.go_btn, "play")
        self.go_btn.setEnabled(False)
        self.go_btn.clicked.connect(self._start)
        notice = QLabel(SHORT)
        notice.setObjectName("hint")
        notice.setWordWrap(True)
        notice.setToolTip(DISCLAIMER)
        bottom = QHBoxLayout()
        bottom.addWidget(notice, 1)
        for b in (self.all_btn, self.report_btn, self.save_btn, self.stop_btn, self.close_btn, self.go_btn):
            bottom.addWidget(b)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(10)
        lay.addWidget(title)
        lay.addWidget(hint)
        lay.addWidget(self.banner)
        lay.addWidget(self.table, 3)
        lay.addWidget(self.detail)
        lay.addWidget(self.options)
        lay.addWidget(self.run_view, 2)
        lay.addLayout(bottom)

        self._fill()
        if not self.audits:
            self.banner.show_msg("ok", "No VM has a change that Ferry makes by default. Optional changes are in "
                                       "'Fix this VM'.")
            self.all_btn.setEnabled(False)
            return
        self.banner.show_msg("info", f"Reading {len(self.audits)} VMs (read-only): agent, drivers, pending changes…")
        self.all_btn.setEnabled(False)
        self._read = workers.start(job_queue_read, ep, [(a.node, a.vmid) for a in self.audits], with_events=True,
                                   on_done=self._have_infos,
                                   on_error=lambda e: self.banner.show_msg("fail", f"Could not read the VMs. {e}"))
        self._read.signals.stage.connect(lambda s: self.banner.show_msg("info", s + " (read-only)"))

    # ---------------------------------------------------------------- table
    def _fill(self):
        t = self.table
        t.blockSignals(True)
        t.setRowCount(0)
        for i, a in enumerate(self.audits):
            t.insertRow(i)
            it = cell(a.name, data=i, bold=True)
            it.setFlags(it.flags() & ~Qt.ItemIsUserCheckable)
            t.setItem(i, 0, it)
            t.setItem(i, 1, cell(f"{a.node} / {a.vmid}"))
            t.setItem(i, 2, cell(""))
            t.setItem(i, 3, badge("reading…", "muted"))
        t.blockSignals(False)

    def _have_infos(self, infos):
        self.infos = infos
        common = None
        for a in self.audits:
            names = [n for n, _ in (infos.get(a.vmid) or {}).get("backups", [])]
            common = names if common is None else [n for n in common if n in names]
        self.backup_to.blockSignals(True)
        self.backup_to.clear()
        self.backup_to.addItems(common or [])
        self.backup_to.blockSignals(False)
        self.backup.blockSignals(True)
        self.backup.setEnabled(bool(common))
        self.backup.setChecked(bool(common))            # a backup first is the default
        self.backup.blockSignals(False)
        self.backup_to.setEnabled(bool(common))
        self.backup_hint.setText("" if common else "No backup storage is available to every VM here: back them up "
                                                   "yourself first, or fix them one by one.")
        self.all_btn.setEnabled(True)
        self._rebuild()
        ready = sum(1 for e in self.entries.values() if e["opt"])
        self.banner.show_msg("info" if ready else "warn",
                             f"{ready} of {len(self.audits)} VMs are ready for the queue. Nothing has been changed. "
                             "Tick the ones to change, then start.")

    def _options(self):
        return (self.backup_to.currentText() if self.backup.isChecked() and self.backup_to.count() else None,
                self.keep_ip.isChecked(), self.tweaks.isChecked())

    def _rebuild(self, *_):
        """Work out again what the queue would do with every VM (pure: nothing is read or changed)."""
        if not self.infos or self.busy:
            return
        backup, keep_ip, tweaks = self._options()
        t = self.table
        ticked = {self.audits[r].vmid for r in range(t.rowCount()) if t.item(r, 0).checkState() == Qt.Checked}
        t.blockSignals(True)
        for r, a in enumerate(self.audits):
            info = self.infos.get(a.vmid) or {"error": "not read"}
            e = ({"opt": None, "lines": [], "skip": "could not be read: " + info["error"]} if "error" in info
                 else queue_entry(a.fixes, info, backup, keep_ip, tweaks))
            self.entries[a.vmid] = e
            it = t.item(r, 0)
            if e["opt"]:
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(Qt.Checked if a.vmid in ticked else Qt.Unchecked)
                t.setItem(r, 2, cell(f"{len(e['lines'])} setting{'s' if len(e['lines']) != 1 else ''}"))
                t.setItem(r, 3, badge("ready" + ("" if info.get("status") == "running" else ", VM is off"), "ok"))
            else:
                it.setFlags(it.flags() & ~Qt.ItemIsUserCheckable)
                it.setData(Qt.CheckStateRole, None)
                t.setItem(r, 2, cell("—"))
                st = cell("left out: " + e["skip"])
                st.setToolTip(plain_tip(e["skip"]))
                t.setItem(r, 3, st)
        t.blockSignals(False)
        self._ticked()
        self._show_detail()

    def _chosen(self) -> list[VMAudit]:
        t = self.table
        return [a for r, a in enumerate(self.audits)
                if t.item(r, 0).checkState() == Qt.Checked and (self.entries.get(a.vmid) or {}).get("opt")]

    def _ticked(self, *_):
        n = len(self._chosen())
        self.go_btn.setText(f"Fix {n} VM{'s' if n != 1 else ''}…")
        self.go_btn.setEnabled(n > 0 and not self.busy)

    def _tick_all(self):
        t = self.table
        t.blockSignals(True)
        for r, a in enumerate(self.audits):
            if (self.entries.get(a.vmid) or {}).get("opt"):
                t.item(r, 0).setCheckState(Qt.Checked)
        t.blockSignals(False)
        self._ticked()

    def _show_detail(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows or self.busy:
            return
        a = self.audits[rows[0].row()]
        e = self.entries.get(a.vmid)
        if not e:
            return
        if e["opt"]:
            self.detail.setPlainText(f"{a.name} (ID {a.vmid}) on {a.node}: what Ferry will tell Proxmox\n"
                                     + "\n".join(e["lines"]))
        else:
            self.detail.setPlainText(f"{a.name} (ID {a.vmid}) on {a.node} is left out:\n{e['skip']}")

    # ---------------------------------------------------------------- run
    def reject(self):
        if self.busy:
            QMessageBox.information(self, "Still working", "Ferry is changing a VM. Use 'Stop after this VM' and wait "
                                                           "until it has finished.")
            return
        super().reject()

    def _start(self):
        chosen = self._chosen()
        if not chosen:
            return
        backup, _, _ = self._options()
        lines = "\n".join(f"•  {a.name} (ID {a.vmid}) on node {a.node}: {len(self.entries[a.vmid]['lines'])} setting(s)"
                          for a in chosen)
        msg = (f"Change {'these ' + str(len(chosen)) + ' VMs, one after another' if len(chosen) > 1 else 'this VM'}?\n\n"
               f"{lines}\n\nEach VM that is running is shut down, "
               + (f"backed up to {backup}, " if backup else "") + "changed and started again. A VM that doesn't come "
               "back is put back as it was."
               + ("" if backup else "\n\nNo backup is taken first.") + f"\n\n{DISCLAIMER}")
        if QMessageBox.question(self, "Change these VMs?", msg) != QMessageBox.Yes:
            return
        self.queue, self.reps, self._stop, self.busy = list(chosen), [], False, True
        self._total = len(chosen)
        for w in (self.options, self.detail, self.all_btn, self.go_btn, self.report_btn, self.save_btn):
            w.hide()
        self.banner.hide()
        self.run_view.show()
        self.stop_btn.show()
        self.stop_btn.setEnabled(len(chosen) > 1)
        self.close_btn.setEnabled(False)
        self.log.clear()
        t = self.table
        t.blockSignals(True)
        for r, a in enumerate(self.audits):
            t.item(r, 0).setFlags(t.item(r, 0).flags() & ~Qt.ItemIsUserCheckable)
            if a in chosen:
                t.setItem(r, 3, badge("waiting", "muted"))
        t.blockSignals(False)
        self._next()

    def _row(self, a) -> int:
        return self.audits.index(a)

    def _line(self, mark, text):
        self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {mark} {text}")

    def _next(self):
        if not self.queue:
            return self._done()
        a = self.queue.pop(0)
        self._current = a
        e = self.entries[a.vmid]
        n = self._total - len(self.queue)
        self.table.setItem(self._row(a), 3, badge("running", "info"))
        self.table.scrollToItem(self.table.item(self._row(a), 0))
        self.stage.setText(f"VM {n} of {self._total}: {a.name}")
        self._line("▸", f"{a.name} (ID {a.vmid}) on {a.node}")
        task = workers.start(job_queue_fix, self.ep, a.node, a.vmid, a.name, e["opt"], dict(self.infos[a.vmid]["cfg"]),
                             with_events=True, on_done=self._one_done, on_error=self._one_error)
        task.signals.stage.connect(lambda s: self._line("•", s))
        task.signals.log.connect(lambda m, lvl: self._line({"ok": "✔", "warn": "!", "error": "✘"}.get(lvl, "•"), m))

    def _one_done(self, rep):
        a = self._current
        self.reps.append(rep)
        res = str(rep.get("result", "failed"))
        good = res.startswith(("success", "nothing"))
        note = rep.get("error") or rep.get("warning") or (f"restore point: {rep['backup']}" if rep.get("backup") else "")
        it = badge({"success": "done", "nothing to change": "nothing to change"}.get(res, res),
                   "ok" if res in ("success", "nothing to change") else ("warn" if good else "fail"))
        it.setToolTip(plain_tip(str(note)))
        self.table.setItem(self._row(a), 3, it)
        self._line("✔" if good else "✘", f"{a.name}: {res}" + (f" ({note})" if note else ""))
        if (not good and self.halt.isChecked()) or self._stop:
            why = "the queue was stopped" if self._stop and good else "a VM before it failed"
            for b in self.queue:
                self.table.setItem(self._row(b), 3, badge("not started", "muted"))
                self.reps.append({"vm": b.name, "vmid": b.vmid, "node": b.node, "result": "not started", "error": why})
            self.queue = []
        self._next()

    def _one_error(self, e):
        """The job itself couldn't run (an unknown host, a cancel): nothing after it is started."""
        a = self._current
        self.reps.append({"vm": a.name, "vmid": a.vmid, "node": a.node, "result": "failed", "error": str(e)})
        self.table.setItem(self._row(a), 3, badge("failed", "fail"))
        self._line("✘", f"{a.name}: {e}")
        for b in self.queue:
            self.table.setItem(self._row(b), 3, badge("not started", "muted"))
            self.reps.append({"vm": b.name, "vmid": b.vmid, "node": b.node, "result": "not started",
                              "error": "a VM before it failed"})
        self.queue = []
        self._done()

    def _ask_stop(self):
        self._stop = True
        self.stop_btn.setEnabled(False)
        self._line("!", "The queue stops after this VM")

    def _done(self):
        self.busy = False
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.stop_btn.hide()
        self.close_btn.setEnabled(True)
        ok = [r for r in self.reps if str(r.get("result", "")).startswith(("success", "nothing"))]
        bad = [r for r in self.reps if r.get("result") == "failed"]
        skipped = [r for r in self.reps if r.get("result") == "not started"]
        text = f"{len(ok)} of {len(self.reps)} VMs done."
        if bad:
            text += " Failed and put back as it was: " + ", ".join(str(r.get("vm")) for r in bad) + "."
        if skipped:
            text += " Not started: " + ", ".join(str(r.get("vm")) for r in skipped) + "."
        self.stage.setText("Queue finished")
        self.banner.show_msg("ok" if len(ok) == len(self.reps) else ("warn" if ok else "fail"), text)
        self._report = write_queue_report(self.reps, str(getattr(self.ep, "host", "")))
        self.report_btn.setVisible(bool(self._report))
        self.save_btn.setVisible(bool(self._report))
        self.changed.emit()

    def _open_report(self):
        if not open_file(self._report):
            QMessageBox.information(self, "Report", f"The report is saved here:\n{self._report}")

    def _save_report(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save the report", "ferry-fix-queue-report.html", "Web page (*.html)")
        if not path:
            return
        if not path.lower().endswith((".html", ".htm")):
            path += ".html"
        try:
            with open(self._report, encoding="utf-8") as src, open(path, "w", encoding="utf-8") as out:
                out.write(src.read())
            self.banner.show_msg("ok", f"Report saved to {path}")
        except OSError as e:
            self.banner.show_msg("fail", f"Could not save the report. {e}")
