"""The Optimize page's 'Fix this VM' dialog: choose changes, see exactly what Proxmox will be told, then run."""

from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from ..audit import FIXES, VMAudit
from ..connectors import connect
from ..fixer import (DRIVER_FIXES, FixOptions, apply_fixes, driver_proof, dry_run, inspect, latest_report, prepare,
                     preview, restart_vm, retry_network, steps)
from ..legal import DISCLAIMER, SHORT
from . import workers
from .widgets import Banner, set_icon, subhead


def _conn(ep, node):
    c = connect(ep)
    c.set_node(node)
    return c


def job_inspect(ep, node, vmid, want_ip=False):
    with _conn(ep, node) as c:
        return inspect(c, vmid, want_ip)


def job_auto(ep, node, vmid, host, user, password, events=None):
    """Step 1 without the console, using the guest's administrator sign-in for this run only."""
    from ..guest import GuestLogin, auto_prepare

    login = GuestLogin(host, user, password)
    try:
        with _conn(ep, node) as c:
            return auto_prepare(c, vmid, login, events)
    finally:
        login.forget()


def job_prepare(ep, node, vmid, restart, events=None):
    with _conn(ep, node) as c:
        return prepare(c, vmid, restart, events)


def job_restart(ep, node, vmid, events=None):
    with _conn(ep, node) as c:
        return restart_vm(c, vmid, events)


def job_retry_net(ep, node, vmid, events=None):
    with _conn(ep, node) as c:
        return retry_network(c, vmid, events)


GUIDE_DRIVERS = """<b>What to do, step by step</b>
<ol style="margin-left:-20px">
<li><b>Testing on a clone?</b> First, in Proxmox: the clone → Hardware → Network Device → Edit → tick
<i>Advanced</i> → tick <i>Disconnect</i>, so it can't clash with the original server's IP address.</li>
<li>Click <b>Attach the drivers…</b> below. Ferry adds the virtio-win CD and a small temporary disk, switches the
guest agent on and (if ticked) restarts the VM.</li>
<li>Open the VM's screen: Proxmox → the VM → <b>Console</b>, and log in to Windows.</li>
<li>In Windows open <b>File Explorer → This PC → CD Drive (virtio-win)</b> and double-click
<b>virtio-win-guest-tools.exe</b>. Accept the licence and keep the default choices until it says it finished.</li>
<li>Stay here: Ferry checks every 15 seconds. When the line at the top says <i>guest agent answers · VirtIO drivers
installed</i>, <b>Apply…</b> becomes available.</li>
</ol>"""

GUIDE_AFTER = ("Check in Windows (Proxmox → the VM → Console): <b>ipconfig /all</b> should show the same IP address on a "
               "<i>Red Hat VirtIO Ethernet Adapter</i>, and Device Manager → Storage controllers should list <i>Red Hat "
               "VirtIO SCSI</i>. If something is wrong, the log above has the settings from before; a backup taken "
               "first can be restored in Proxmox → the VM → Backup.")


def job_fix(ep, node, vmid, opt, expected=None, events=None):
    with _conn(ep, node) as c:
        return apply_fixes(c, vmid, opt, events, expected=expected)


def job_dry(ep, node, vmid, opt, expected=None, events=None):
    with _conn(ep, node) as c:
        return dry_run(c, vmid, opt, events, expected=expected)


GUIDE_LINUX = """<b>What Ferry needs before it switches a Linux VM</b>
<ol style="margin-left:-20px">
<li><b>The guest agent.</b> Inside the VM install and start it: <i>apt install qemu-guest-agent</i> (Debian, Ubuntu)
or <i>dnf install qemu-guest-agent</i> (RHEL, Rocky, Alma, Fedora), then <i>systemctl enable --now
qemu-guest-agent</i>. If the agent option is still off in Proxmox, untick the disk and network changes here, apply
'Turn on the QEMU guest agent' alone, and come back.</li>
<li><b>Proof that Linux can boot from a VirtIO disk.</b> Ferry asks the agent, read-only, whether the start-up image
holds the VirtIO SCSI driver. The line above says what it found and what to run if it is missing.</li>
<li>Click <b>Check again</b>. When the proof is there, <b>Apply…</b> becomes available. The network card keeps its MAC
address and its place in the VM, so Linux normally keeps the interface name and its IP settings.</li>
</ol>"""


def open_file(path: str) -> bool:
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices

    return bool(path) and QDesktopServices.openUrl(QUrl.fromLocalFile(path))


class FixDialog(QDialog):
    changed = Signal()                     # the VM was changed: the page audits again

    def __init__(self, parent, ep, a: VMAudit, all_avx2: bool):
        super().__init__(parent)
        self.ep, self.a, self.info, self.busy = ep, a, None, False
        self._backup_set = False
        self.setWindowTitle(f"Fix {a.name}")
        self.setMinimumSize(720, 640)

        title = QLabel(f"{a.name}  ·  VM {a.vmid} on {a.node}")
        title.setObjectName("sectiontitle")
        title.setTextFormat(Qt.PlainText)
        self.state = QLabel("Reading the VM…")
        self.state.setObjectName("hint")
        self.state.setWordWrap(True)
        self.banner = Banner()
        self.net_btn = set_icon(QPushButton("Put the network settings back…"), "zap")
        self.net_btn.clicked.connect(self._retry_net)
        self.net_btn.hide()
        self.recheck_btn = QPushButton("Check again")
        self.recheck_btn.setToolTip("Read the VM again: agent, drivers and pending changes")
        self.recheck_btn.clicked.connect(self._reinspect)
        srow = QHBoxLayout()
        srow.addWidget(self.state, 1)
        srow.addWidget(self.net_btn)
        srow.addWidget(self.recheck_btn)

        # ---- changes
        self.boxes: dict[str, QCheckBox] = {}
        changes = QVBoxLayout()
        changes.setSpacing(6)
        for fx in a.fixes:
            label, default = FIXES[fx]
            cb = QCheckBox(label)
            cb.setChecked(default)
            cb.toggled.connect(self._refresh)
            self.boxes[fx] = cb
            if fx == "cpu":
                row = QHBoxLayout()
                row.addWidget(cb)
                self.cpu_type = QComboBox()
                self.cpu_type.addItem("x86-64-v2-AES (live-migrates to every node)", "x86-64-v2-AES")
                self.cpu_type.addItem("x86-64-v3 (needs AVX2 on every node)", "x86-64-v3")
                self.cpu_type.addItem("host (fastest, no live migration between different CPUs)", "host")
                if not all_avx2:
                    self.cpu_type.model().item(1).setEnabled(False)
                    self.cpu_type.setItemData(1, "Not every node has AVX2: the VM would not start there", Qt.ToolTipRole)
                self.cpu_type.currentIndexChanged.connect(self._refresh)
                row.addWidget(self.cpu_type, 1)
                changes.addLayout(row)
            else:
                changes.addWidget(cb)
        if "tempdisk" not in self.boxes:   # shown once 'Attach the drivers' has added the disk in this dialog
            cb = QCheckBox(FIXES["tempdisk"][0])
            cb.setChecked(True)
            cb.toggled.connect(self._refresh)
            cb.hide()
            self.boxes["tempdisk"] = cb
            changes.addWidget(cb)
        if "sockets" in self.boxes and "numa" in self.boxes:   # one or the other
            self.boxes["sockets"].toggled.connect(lambda on: on and self.boxes["numa"].setChecked(False))
            self.boxes["numa"].toggled.connect(lambda on: on and self.boxes["sockets"].setChecked(False))
        if a.os == "Windows" and ({"cpu", "sockets"} & set(a.fixes)):
            warn = QLabel("CPU type and socket changes can make Windows ask for re-activation, and affect software "
                          "licensed per socket or core.")
            warn.setObjectName("hint")
            warn.setWordWrap(True)
            changes.addWidget(warn)

        # ---- options
        self.backup = QCheckBox("Back up the VM first to")
        self.backup_to = QComboBox()
        self.backup_to.setEnabled(False)
        self.backup.toggled.connect(self.backup_to.setEnabled)
        self.backup.toggled.connect(self._refresh)
        brow = QHBoxLayout()
        brow.addWidget(self.backup)
        brow.addWidget(self.backup_to, 1)
        self.keep_ip = QCheckBox("Keep static IP settings across the network card change")
        self.keep_ip.setChecked(True)
        self.tweaks = QCheckBox("Windows: High performance power plan, hibernation and fast startup off")
        self.tweaks.setChecked(True)
        self.vmtools = QCheckBox("Windows: uninstall VMware Tools")
        self.vbs = QCheckBox("Windows: turn off Memory Integrity / VBS (faster, but less protection)")
        self.vbs.setToolTip("Virtualization-based security protects the Windows kernel. Turning it off removes that "
                            "protection; do it only if your security policy allows it.")
        win = a.os == "Windows"
        for w in (self.tweaks, self.vmtools, self.vbs, self.keep_ip):
            w.setVisible(win)
        opts = QVBoxLayout()
        opts.setSpacing(6)
        opts.addLayout(brow)
        for w in (self.keep_ip, self.tweaks, self.vmtools, self.vbs):
            opts.addWidget(w)

        # ---- drivers step
        self.drv_box = QWidget()
        dl = QVBoxLayout(self.drv_box)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(6)
        self.drv_text = QLabel()
        self.drv_text.setWordWrap(True)
        self.guide = QLabel(GUIDE_DRIVERS)
        self.guide.setTextFormat(Qt.RichText)
        self.guide.setWordWrap(True)
        self.guide.setObjectName("hint")
        self.restart = QCheckBox("Restart the VM now so the CD drive and the guest agent setting take effect")
        self.restart.setChecked(True)
        self.prep_btn = set_icon(QPushButton("Attach the drivers…"), "zap")
        self.prep_btn.clicked.connect(self._prepare)
        self.waiting_lbl = QLabel()
        self.waiting_lbl.setObjectName("hint")
        self.waiting_lbl.setWordWrap(True)
        self.waiting_lbl.hide()
        # after 'Attach the drivers' the dialog checks the VM by itself until the agent and drivers show up
        self.poll = QTimer(self)
        self.poll.setInterval(15000)
        self.poll.timeout.connect(self._poll)
        prow = QHBoxLayout()
        prow.addWidget(self.prep_btn)
        prow.addStretch()
        # hands-free: Ferry signs in to Windows itself and does step 1
        self.auto_box = QWidget()
        al = QVBoxLayout(self.auto_box)
        al.setContentsMargins(0, 0, 0, 8)
        al.setSpacing(6)
        auto_text = QLabel(
            "<b>Let Ferry do this step.</b> Give the Windows administrator sign-in and Ferry attaches the CD, restarts "
            "Windows, installs the VirtIO tools and waits until the drivers are ready. The password is used for this "
            "step only: it stays in memory, is never saved or logged, and is forgotten when the step ends.")
        auto_text.setTextFormat(Qt.RichText)
        auto_text.setWordWrap(True)
        self.g_host = QLineEdit()
        self.g_host.setPlaceholderText("Address of the VM, e.g. 172.16.0.75")
        self.g_host.setToolTip("When Ferry can, it fills this in from the Proxmox node's list of neighbours (the address "
                               "last seen for this VM's network card). Check it is this VM before you sign in.")
        self.g_user = QLineEdit("Administrator")
        self.g_user.setToolTip("The built-in Administrator, or a domain administrator as DOMAIN\\name")
        self.g_pw = QLineEdit()
        self.g_pw.setEchoMode(QLineEdit.Password)
        self.g_pw.setPlaceholderText("Password (not saved)")
        self.auto_btn = set_icon(QPushButton("Install the drivers for me…"), "zap")
        self.auto_btn.setObjectName("primary")
        self.auto_btn.clicked.connect(self._auto)
        for w in (self.g_host, self.g_user, self.g_pw):
            w.textChanged.connect(self._auto_ready)
        grow = QHBoxLayout()
        grow.addWidget(self.g_host, 3)
        grow.addWidget(self.g_user, 2)
        grow.addWidget(self.g_pw, 2)
        arow = QHBoxLayout()
        arow.addWidget(self.auto_btn)
        arow.addStretch()
        al.addWidget(auto_text)
        al.addLayout(grow)
        al.addLayout(arow)
        self.manual_head = subhead("Or do it by hand")
        dl.addWidget(subhead("Step 1: VirtIO drivers"))
        self.linux = a.os == "Linux"
        if self.linux:
            self.guide.setText(GUIDE_LINUX)
        dl.addWidget(self.drv_text)
        dl.addWidget(self.auto_box)
        dl.addWidget(self.manual_head)
        dl.addWidget(self.guide)
        dl.addWidget(self.restart)
        dl.addLayout(prow)
        dl.addWidget(self.waiting_lbl)

        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setObjectName("log")
        self.preview.setMinimumHeight(120)
        self.preview.setLineWrapMode(QPlainTextEdit.NoWrap)

        form = QWidget()
        fl = QVBoxLayout(form)
        fl.setContentsMargins(0, 0, 8, 0)
        fl.setSpacing(10)
        if a.fixes:
            fl.addWidget(subhead("Changes"))
        fl.addLayout(changes)
        fl.addWidget(subhead("Before and around the change"))
        fl.addLayout(opts)
        fl.addWidget(self.drv_box)
        fl.addWidget(subhead("What Ferry will tell Proxmox"))
        fl.addWidget(self.preview)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form)
        self.form_scroll = scroll

        # ---- run view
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
        self.after = QLabel(GUIDE_AFTER)
        self.after.setTextFormat(Qt.RichText)
        self.after.setWordWrap(True)
        self.after.setObjectName("hint")
        self.after.hide()
        rl.addWidget(self.after)
        self.run_view.hide()

        self.apply_btn = QPushButton("Apply…")
        self.apply_btn.setObjectName("primary")
        set_icon(self.apply_btn, "play")
        self.apply_btn.clicked.connect(self._apply)
        self.apply_btn.setEnabled(False)
        self.dry_btn = QPushButton("Dry run")
        self.dry_btn.setToolTip("Run every check of a real run and show what would happen. Nothing is changed: the VM "
                                "keeps running and Proxmox is only read.")
        self.dry_btn.clicked.connect(self._dry)
        self.dry_btn.setEnabled(False)
        self.report_btn = set_icon(QPushButton("Open report"), "folder")
        self.report_btn.setToolTip("The report of this run as a page you can read, print or send")
        self.report_btn.clicked.connect(self._open_report)
        self.report_btn.hide()
        self.save_btn = QPushButton("Save report…")
        self.save_btn.clicked.connect(self._save_report)
        self.save_btn.hide()
        self._report_path, self._report_html = "", ""
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        self.back_btn = QPushButton("Back to the VM")
        self.back_btn.setToolTip("Read the VM again and continue with the next step")
        self.back_btn.clicked.connect(self._back)
        self.back_btn.hide()
        notice = QLabel(SHORT)
        notice.setObjectName("hint")
        notice.setWordWrap(True)
        notice.setToolTip(DISCLAIMER)
        bottom = QHBoxLayout()
        bottom.addWidget(notice, 1)
        bottom.addWidget(self.report_btn)
        bottom.addWidget(self.save_btn)
        bottom.addWidget(self.back_btn)
        bottom.addWidget(self.close_btn)
        bottom.addWidget(self.dry_btn)
        bottom.addWidget(self.apply_btn)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 16)
        lay.setSpacing(10)
        lay.addWidget(title)
        lay.addLayout(srow)
        lay.addWidget(self.banner)
        lay.addWidget(scroll, 1)
        lay.addWidget(self.run_view, 1)
        lay.addLayout(bottom)
        self.drv_box.hide()
        workers.start(job_inspect, ep, a.node, a.vmid, True, on_done=self._inspected, on_error=self._inspect_err)

    # ---------------------------------------------------------------- state
    def reject(self):
        if self.busy:
            QMessageBox.information(self, "Still working", "Ferry is changing the VM. Wait until it has finished.")
            return
        self.poll.stop()
        self.g_pw.clear()
        super().reject()

    def _poll(self):
        """A quiet read-only check while the user installs the drivers inside Windows."""
        if self.busy or not self.isVisible():
            return
        self._last_check = time.strftime("%H:%M:%S")
        workers.start(job_inspect, self.ep, self.a.node, self.a.vmid, on_done=self._polled,
                      on_error=lambda e: None)

    def _polled(self, info):
        if self.busy:
            return
        was_ok = self.info and self.info.get("drivers") is True
        self._inspected(info)
        if info.get("drivers") is True and not was_ok:
            self.poll.stop()
            self.banner.show_msg("ok", "The guest agent answers and the VirtIO drivers are installed. Check the "
                                       "changes below and click Apply.")

    def _inspect_err(self, e):
        self.state.setText("")
        self.banner.show_msg("fail", f"Could not read the VM. {e}")

    def _inspected(self, info):
        self.info = info
        if info.get("guest_ip") and not self.g_host.text():
            self.g_host.setText(info["guest_ip"])        # found in the node's neighbour table; the user can correct it
        bits = [info["status"]]
        bits.append("guest agent answers" if info["agent"] else "guest agent doesn't answer")
        if info["drivers"] is not None and self.linux:
            bits.append("Linux can boot from VirtIO" if info["drivers"] else "not ready for VirtIO yet")
        elif info["drivers"] is not None:
            bits.append("VirtIO drivers installed" if info["drivers"] else "VirtIO drivers not installed yet")
        if info["prepared"]:
            bits.append("virtio-win CD attached by Ferry")
        if info.get("pending"):
            bits.append("waiting for a restart: " + ", ".join(info["pending"]))
        self.state.setText("  ·  ".join(bits))
        self.backup_to.clear()
        for name, kind in info["backups"]:
            self.backup_to.addItem(f"{name}  ({kind})", name)
        self.backup.setEnabled(self.backup_to.count() > 0)
        if self.backup_to.count() and not self._backup_set:   # a backup first is the default, once per dialog
            self.backup.setChecked(True)
            self._backup_set = True
        if not self.backup_to.count():
            self.backup.setChecked(False)
        self.net_btn.setVisible(bool(info.get("network_retry")) and info["agent"])
        if info.get("network_retry"):
            from ..netkeep import describe
            self.banner.show_msg("warn", "The last run couldn't put the network settings back: "
                                 + describe(info["network_retry"])
                                 + (". Click 'Put the network settings back…' to try again." if info["agent"] else
                                    ". Start the VM and click 'Check again', then try again."))
        from ..winopt import ferry_temp_disk

        self.boxes["tempdisk"].setVisible(bool(ferry_temp_disk(info["cfg"])))
        self.recheck_btn.setEnabled(True)
        self._refresh()

    def _opts(self) -> FixOptions:
        return FixOptions(
            fixes={fx for fx, cb in self.boxes.items() if cb.isChecked() and not cb.isHidden()},
            cpu_type=self.cpu_type.currentData() if "cpu" in self.boxes else "x86-64-v2-AES",
            backup_storage=self.backup_to.currentData() if self.backup.isChecked() else None,
            keep_ip=self.keep_ip.isChecked(), tweaks=self.tweaks.isChecked() and self.a.os == "Windows",
            remove_vmware_tools=self.vmtools.isChecked(), vbs_off=self.vbs.isChecked(),
            drivers_confirmed=False)

    def _refresh(self, *_):
        if not self.info:
            return
        o = self._opts()
        need = bool(o.fixes & DRIVER_FIXES)
        proof, proof_text = driver_proof(self.info, o.fixes)
        drivers_ok = proof is True
        self.drv_box.setVisible(need and not drivers_ok)
        self.keep_ip.setVisible("nics" in o.fixes and self.a.os == "Windows")
        if need and not drivers_ok and self.linux:
            self.drv_text.setText(
                (proof_text + "." if proof_text else
                 ("The VM is off: start it, then click Check again. " if self.info["status"] != "running" else
                  "Ferry can't see inside this VM yet (the guest agent doesn't answer). "))
                + ("" if proof_text else "Linux has the VirtIO drivers in its kernel, but Ferry switches the disks only "
                   "after it has seen, through the guest agent, that Linux can boot from them."))
            for w in (self.auto_box, self.manual_head, self.restart, self.prep_btn, self.waiting_lbl):
                w.hide()
            if self.poll.isActive():
                self.poll.stop()
        elif need and not drivers_ok:
            agent = self.info["agent"]
            self.drv_text.setText(
                ("The guest agent answers but the VirtIO drivers aren't installed yet. " if agent else
                 "Ferry can't see inside this VM yet (no guest agent). ")
                + "Windows needs the VirtIO drivers before the disks and network can switch. Ferry puts the virtio-win CD and "
                "a small temporary disk in the VM and turns the guest agent on. Then, inside Windows, run virtio-win-guest-tools.exe from the CD; it installs "
                "the drivers and the guest agent. Ferry then sees the drivers by itself.")
            waiting = self.info["prepared"] and self.info["status"] == "running" and bool(self.info.get("pending"))
            # drivers in the store but vioscsi not boot-start, and Ferry's temporary disk is gone: add it again
            reattach = (agent and self.info["prepared"] and not self.info.get("temp_disk") and not waiting
                        and self.info.get("drivers_detail", "").startswith("The VirtIO SCSI driver is installed"))
            if reattach:
                self.drv_text.setText(self.info["drivers_detail"] + ".")
            if waiting:
                self.drv_text.setText(
                    "The virtio-win CD is attached but the VM hasn't been fully restarted yet, so Windows can't see it "
                    "(still waiting: " + ", ".join(self.info["pending"]) + "). Click 'Restart the VM…', then run "
                    "virtio-win-guest-tools.exe from the CD inside Windows.")
            self.prep_btn.setText("Restart the VM…" if waiting else "Attach the drivers…")
            self.prep_btn.setVisible(waiting or reattach or not self.info["prepared"])
            hands_free = self.info["status"] == "running" and not reattach
            self.auto_box.setVisible(hands_free)
            self.manual_head.setVisible(hands_free)
            self._auto_ready()
            self.restart.setVisible(not self.info["prepared"] and self.info["status"] == "running")
            watching = (self.info["prepared"] and self.info["status"] == "running" and not waiting and not reattach)
            self.waiting_lbl.setVisible(watching)
            if watching:
                self.waiting_lbl.setText(
                    "<b>Ferry is waiting for the drivers.</b> Run virtio-win-guest-tools.exe in Windows now (step 4 "
                    "above). Ferry checks the VM every 15 seconds and enables Apply as soon as the guest agent answers "
                    "and the drivers are there. You don't need to close this window."
                    + (" Last check: " + self._last_check if getattr(self, "_last_check", "") else ""))
                if not self.poll.isActive() and not self.busy:
                    self.poll.start()
            elif self.poll.isActive():
                self.poll.stop()
        elif self.poll.isActive():
            self.poll.stop()
            self.waiting_lbl.hide()
        lines = preview(self.info["cfg"], o)
        todo = steps(self.info["cfg"], o, self.info["status"] == "running")
        order = "\n".join(f"  {n}. {t}" for n, t in enumerate(todo, 1))
        self.preview.setPlainText(("\n".join(lines) if lines else "Nothing to change.")
                                  + ("\n\nOrder of steps:\n" + order if lines and todo else ""))
        can = bool(lines) and (not need or drivers_ok)
        self.apply_btn.setEnabled(can and not self.busy)
        self.dry_btn.setEnabled(bool(lines) and not self.busy)

    # ---------------------------------------------------------------- actions
    def _confirm(self, what: str) -> bool:
        return QMessageBox.question(self, "Change this VM?", f"{what}\n\nVM: {self.a.name} (ID {self.a.vmid})\n"
                                                            f"Node: {self.a.node}\n\n{DISCLAIMER}") == QMessageBox.Yes

    def _run_view(self):
        self.busy = True
        self.form_scroll.hide()
        self.run_view.show()
        self.apply_btn.setEnabled(False)
        self.dry_btn.setEnabled(False)
        self.close_btn.setEnabled(False)
        self.back_btn.hide()
        self.report_btn.hide()
        self.save_btn.hide()
        self.after.hide()
        self.recheck_btn.setEnabled(False)
        self.net_btn.setEnabled(False)
        self.banner.hide()
        self.bar.setRange(0, 0)
        self.log.clear()

    def _wire(self, t):
        t.signals.stage.connect(lambda s: (self.stage.setText(s), self._line("•", s)))
        t.signals.log.connect(lambda m, lvl: self._line({"ok": "✔", "warn": "!", "error": "✘"}.get(lvl, "•"), m))

    def _line(self, mark, text):
        self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {mark} {text}")

    def _finish(self, ok: bool, msg: str, changed: bool = True):
        self.busy = False
        self.bar.setRange(0, 1)
        self.bar.setValue(1)
        self.close_btn.setEnabled(True)
        self.stage.setText("Done" if ok else "Stopped")
        self.banner.show_msg("ok" if ok else "fail", msg)
        self.back_btn.show()
        if changed:
            self.changed.emit()

    def _offer_report(self, path: str = "", html: str = ""):
        """Show the report buttons: a page already on disk (a real run) or one kept in memory (a dry run)."""
        self._report_path, self._report_html = path, html
        self.report_btn.setVisible(bool(path))
        self.save_btn.setVisible(bool(path or html))

    def _open_report(self):
        if not open_file(self._report_path):
            QMessageBox.information(self, "Report", f"The report is saved here:\n{self._report_path}\n\nUse 'Save "
                                                    "report…' to put a copy where you can open it.")

    def _save_report(self):
        from PySide6.QtWidgets import QFileDialog

        name = f"ferry-report-{self.a.name}-vm{self.a.vmid}.html".replace(" ", "-").replace("/", "-")
        path, _ = QFileDialog.getSaveFileName(self, "Save the report", name, "Web page (*.html)")
        if not path:
            return
        if not path.lower().endswith((".html", ".htm")):
            path += ".html"
        try:
            html = self._report_html
            if not html:
                with open(self._report_path, encoding="utf-8") as f:
                    html = f.read()
            with open(path, "w", encoding="utf-8") as f:
                f.write(html)
            self.banner.show_msg("ok", f"Report saved to {path}")
        except OSError as e:
            self.banner.show_msg("fail", f"Could not save the report. {e}")

    def _run_failed(self, e):
        """A real run stopped: its log and report were still written."""
        self._finish(False, e)
        rep_, path = latest_report(self.a.vmid)
        if path and rep_ and rep_.get("error") and str(rep_["error"]) in str(e):
            self._offer_report(path)

    def _dry(self):
        o = self._opts()
        self._run_view()
        self.stage.setText("Dry run: nothing is changed")

        def done(rep_):
            from ..report import fix_html

            n = len(rep_.get("problems") or [])
            msg = {"dry run: ready": "Dry run finished: a real run would go ahead. Nothing was changed.",
                   "dry run: nothing to change": "Dry run finished: nothing needs changing."}.get(
                rep_["result"], f"Dry run finished: {n} thing{'s' if n != 1 else ''} would stop a real run. "
                                "Nothing was changed.\n• " + "\n• ".join(rep_.get("problems") or []))
            self._finish(True, msg, changed=False)
            if n:
                self.banner.show_msg("warn", msg)
            self._offer_report(html=fix_html(rep_))

        t = workers.start(job_dry, self.ep, self.a.node, self.a.vmid, o, dict(self.info["cfg"]), with_events=True,
                          on_done=done, on_error=lambda e: self._finish(False, e, changed=False))
        self._wire(t)

    def _auto_ready(self, *_):
        self.auto_btn.setEnabled(bool(self.g_host.text().strip() and self.g_user.text().strip() and self.g_pw.text())
                                 and not self.busy)

    def _auto(self):
        host, user = self.g_host.text().strip(), self.g_user.text().strip()
        if not self._confirm(f"Sign in to Windows at {host} as {user}, attach the virtio-win CD and a 1 GiB temporary "
                             "disk, restart Windows if needed, and install the VirtIO drivers and the guest agent?\n"
                             "Disks and network are not switched yet: you check and apply that afterwards."):
            return
        self._run_view()

        def done(msg):
            self.g_pw.clear()
            self._finish(True, msg)
        t = workers.start(job_auto, self.ep, self.a.node, self.a.vmid, host, user, self.g_pw.text(),
                          with_events=True, on_done=done, on_error=lambda e: self._finish(False, e))
        self._wire(t)

    def _reinspect(self):
        self.recheck_btn.setEnabled(False)
        self.state.setText("Reading the VM…")
        workers.start(job_inspect, self.ep, self.a.node, self.a.vmid, on_done=self._inspected,
                      on_error=self._inspect_err)

    def _back(self):
        """From the run view back to the form, with fresh facts: the next step without closing the dialog."""
        self.run_view.hide()
        self.back_btn.hide()
        self.report_btn.hide()
        self.save_btn.hide()
        self.banner.hide()
        self.form_scroll.show()
        self.net_btn.setEnabled(True)
        self._reinspect()

    def _retry_net(self):
        if not self._confirm("Put the saved static IP settings back on the VM's network card, through the guest agent?"):
            return
        self._run_view()
        t = workers.start(job_retry_net, self.ep, self.a.node, self.a.vmid, with_events=True,
                          on_done=lambda m: (self._finish(True, m), self.after.show()),
                          on_error=lambda e: self._finish(False, e))
        self._wire(t)

    def _prepare(self):
        if self.info["prepared"] and self.info.get("temp_disk", True):
            if not self._confirm("Shut the VM down and start it again, so the CD drive and the guest agent setting "
                                 "take effect?"):
                return
            self._run_view()
            t = workers.start(job_restart, self.ep, self.a.node, self.a.vmid, with_events=True,
                              on_done=lambda m: self._finish(True, m), on_error=lambda e: self._finish(False, e))
            self._wire(t)
            return
        restart = self.restart.isChecked() and self.info["status"] == "running" and not self.info["prepared"]
        if not self._confirm("Attach the virtio-win CD and a 1 GiB temporary disk, and turn the guest agent on?\n"
                             "In detail: the virtio-win ISO goes into the VM's CD drive (a disc that is in it now is "
                             "replaced), a 1 GiB disk is created on the storage of the VM's first disk, the SCSI "
                             "controller type is set to VirtIO SCSI if no disk uses another one, and a line is added "
                             "to the VM's notes. If the ISO isn't on the cluster yet, Ferry downloads it once "
                             "(several hundred MB)."
                             + ("\nThe VM is shut down and started again." if restart else
                                "\nThe changes take effect at the VM's next full power-off and start.")):
            return
        self._run_view()
        t = workers.start(job_prepare, self.ep, self.a.node, self.a.vmid, restart, with_events=True,
                          on_done=lambda m: self._finish(True, m), on_error=lambda e: self._finish(False, e))
        self._wire(t)

    def _apply(self):
        o = self._opts()
        lines = preview(self.info["cfg"], o)
        running = self.info["status"] == "running"
        if not self._confirm(("The VM is shut down, changed and started again.\n" if running else "") +
                             f"{len(lines)} configuration change(s)" +
                             (f", backup to {o.backup_storage} first" if o.backup_storage else "") + "."):
            return
        self._run_view()

        def done(rep):
            msg = {"success": "Changes applied.", "nothing to change": "Nothing needed changing."}.get(rep["result"],
                                                                                                    rep["result"])
            if rep.get("warning"):
                msg = "Changes applied, with a warning. " + rep["warning"]
            if rep.get("backup"):
                msg += f" Restore point: {rep['backup']}."
            self._finish(True, msg + f" Log: {rep.get('log', '')}")
            if rep.get("warning"):
                self.banner.show_msg("warn", msg + f" Log: {rep.get('log', '')}")
            self.after.setVisible(self.a.os == "Windows")
            self._offer_report(rep.get("report", ""))

        t = workers.start(job_fix, self.ep, self.a.node, self.a.vmid, o, dict(self.info["cfg"]), with_events=True,
                          on_done=done, on_error=self._run_failed)
        self._wire(t)
