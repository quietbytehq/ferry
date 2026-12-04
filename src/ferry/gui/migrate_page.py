"""Migrate page: a four-step flow — choose VM, destination, checks, migrate."""

from __future__ import annotations

import time
from html import escape as esc

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame, QScrollArea, QCheckBox, QComboBox, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from .. import config as cfg
from ..connectors import connect
from ..migrate import Options, plan, run
from ..models import OSFamily, VMSpec, human
from ..winopt import WinProfile, virtio_supported, windows_ostype
from . import workers
from .style import GREEN, MUTED, RED
from .icons import icon
from .widgets import Banner, Stepper, badge, card, cell, checks_table, fill_checks, page_header, set_icon, subhead, table

SUPPORTED_ROUTES = {("vmware", "proxmox"), ("esxssh", "proxmox"), ("vmware", "hyperv"), ("esxssh", "hyperv")}
STEPS = ["Choose VM", "Destination", "Checks", "Migrate"]


# ---- background jobs (run in worker threads; each opens its own connections) ----
def job_list_vms(ep):
    with connect(ep) as c:
        return c.list_vms()


def job_dest_info(ep, node=None):
    with connect(ep) as c:
        nodes = []
        if ep.type == "proxmox":
            nodes = c.nodes()
            if node:
                c.set_node(node)
            node = c.node
            try:
                ns = c.node_status()
                for n in nodes:
                    if n["name"] == node:
                        n["mem_free"] = ns["mem_free"]
            except Exception:  # noqa: BLE001
                pass
        bridges = c.bridges() if hasattr(c, "bridges") else []
        return ep.type, c.storage(), bridges, nodes, node


def job_plan(src_ep, dst_ep, vm, opt):
    with connect(src_ep) as src, connect(dst_ep) as dst:
        return plan(src, dst, vm, opt)


def job_migrate(src_ep, dst_ep, vm, opt, events=None):
    with connect(src_ep) as src, connect(dst_ep) as dst:
        rep = run(src, dst, vm, opt, events)
    rep.save()
    return rep


class MigratePage(QWidget):
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.endpoints: dict[str, cfg.Endpoint] = {}
        self.vms: list[VMSpec] = []
        self.spec: VMSpec | None = None
        self.task = None
        self.running = False

        self.steps = Stepper(STEPS)
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_choose())
        self.stack.addWidget(self._build_dest())
        self.stack.addWidget(self._build_checks())
        self.stack.addWidget(self._build_run())

        self.back = set_icon(QPushButton("Back"), "arrow-left")
        self.next = QPushButton("Next")
        self.next.setObjectName("primary")
        self.next.setLayoutDirection(Qt.RightToLeft)  # icon after the text
        for b in (self.back, self.next):
            b.setCursor(Qt.PointingHandCursor)
        self.back.clicked.connect(self._back)
        self.next.clicked.connect(self._next)
        nav = QHBoxLayout()
        nav.addWidget(self.back)
        nav.addStretch()
        nav.addWidget(self.next)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(34, 28, 34, 24)
        lay.setSpacing(16)
        lay.addWidget(page_header("Migrate a VM", "Ferry checks space on both sides first, copies the disks, then verifies every byte."))
        lay.addWidget(self.steps)
        lay.addWidget(self.stack, 1)
        lay.addLayout(nav)
        self._goto(0)

    # ============================ step 1: choose VM ============================
    def _build_choose(self):
        self.src_combo = QComboBox()
        self.src_combo.setMinimumWidth(260)
        self.src_combo.currentIndexChanged.connect(self._load_vms)
        self.refresh_btn = set_icon(QPushButton("Refresh"), "refresh")
        self.refresh_btn.clicked.connect(self._load_vms)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search VMs…")
        self.search.addAction(icon("search", "#97A3AF", 16), QLineEdit.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(240)
        self.search.textChanged.connect(self._filter)
        top = QHBoxLayout()
        src_lbl = QLabel("Source")
        src_lbl.setObjectName("muted")
        top.addWidget(src_lbl)
        top.addWidget(self.src_combo)
        top.addWidget(self.refresh_btn)
        top.addStretch()
        top.addWidget(self.search)

        self.vm_table = table(["VM", "State", "vCPU", "Memory", "Firmware", "Disks", "Size", "Used", "Notes"], stretch_col=8)
        self.vm_table.itemSelectionChanged.connect(self._vm_selected)
        self.vm_table.doubleClicked.connect(lambda *_: self._next())
        self.choose_banner = Banner()

        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(top)
        lay.addWidget(self.choose_banner)
        lay.addWidget(self.vm_table, 1)
        return card(w)

    def set_endpoints(self, endpoints: dict[str, cfg.Endpoint]):
        self.endpoints = endpoints
        cur_src, cur_dst = self.src_combo.currentData(), self.dst_combo.currentData()
        for combo, types, cur in ((self.src_combo, ("esxssh", "vmware", "proxmox", "hyperv"), cur_src),
                                  (self.dst_combo, cfg.DEST_TYPES, cur_dst)):
            combo.blockSignals(True)
            combo.clear()
            for ep in sorted(endpoints.values(), key=lambda e: (types.index(e.type) if e.type in types else 9, e.name)):
                if ep.type in types:
                    combo.addItem(f"{ep.name}  ·  {cfg.TYPE_LABELS[ep.type]}", ep.name)
            i = combo.findData(cur)
            combo.setCurrentIndex(i if i >= 0 else 0)
            combo.blockSignals(False)
        if not endpoints:
            self.choose_banner.show_msg("info", "Add your hypervisors on the Connections page first.")
        elif not self.vms:
            self._load_vms()

    def _load_vms(self):
        name = self.src_combo.currentData()
        if not name or self.running:
            return
        self.vm_table.setRowCount(0)
        self.vms = []
        self.choose_banner.show_msg("info", f"Reading the VM list from {name}…")
        self.refresh_btn.setEnabled(False)
        workers.start(job_list_vms, self.endpoints[name], on_done=self._show_vms, on_error=self._vms_error)

    def _vms_error(self, e):
        self.refresh_btn.setEnabled(True)
        self.choose_banner.show_msg("fail", f"Could not read VMs. {e}")

    def _show_vms(self, vms):
        self.refresh_btn.setEnabled(True)
        self.vms = sorted(vms, key=lambda v: v.name.lower())
        self.choose_banner.hide()
        t = self.vm_table
        t.setRowCount(0)
        for i, vm in enumerate(self.vms):
            t.insertRow(i)
            notes = "; ".join((["has snapshots"] if vm.has_snapshots else []) + vm.warnings)
            vals = [cell(vm.name, data=i, bold=True), badge("running" if vm.power_state == "on" else ("off" if vm.power_state == "off" else vm.power_state),
                          "ok" if vm.power_state == "on" else "muted"), cell(vm.cpus),
                    cell(human(vm.memory_mb * 1024**2)), cell(vm.firmware.value.upper()), cell(len(vm.disks)),
                    cell(human(vm.total_provisioned)), cell(human(vm.total_used)), (badge(notes, "warn") if notes else cell(""))]
            for c, it in enumerate(vals):
                t.setItem(i, c, it)
        self._filter(self.search.text())
        if not self.vms:
            self.choose_banner.show_msg("info", "No VMs found on this host.")
        self._update_nav()

    def _filter(self, text):
        text = text.lower().strip()
        for r in range(self.vm_table.rowCount()):
            self.vm_table.setRowHidden(r, bool(text) and text not in self.vm_table.item(r, 0).text().lower())

    def _vm_selected(self):
        rows = self.vm_table.selectionModel().selectedRows()
        self.spec = self.vms[self.vm_table.item(rows[0].row(), 0).data(Qt.UserRole)] if rows else None
        self._update_nav()

    # ============================ step 2: destination ============================
    def _build_dest(self):
        self.dst_combo = QComboBox()
        self.dst_combo.currentIndexChanged.connect(lambda *_: self._load_dest())
        self.node_combo = QComboBox()
        self.node_combo.activated.connect(lambda *_: self._load_dest(self.node_combo.currentData()))
        self.storage_combo = QComboBox()
        self.bridge_combo = QComboBox()
        self.bridge_combo.setEditable(True)
        self.new_name = QLineEdit()
        self.disk_bus = QComboBox()
        self.disk_bus.addItem("Automatic (best for this guest)", None)
        self.disk_bus.setItemData(0, "IDE for very old guests (Windows 2003/XP, RHEL 5), SATA for Windows, SCSI for Linux", Qt.ToolTipRole)
        for b in ("scsi", "sata", "ide"):
            self.disk_bus.addItem(b.upper(), b)
        self.nic_model = QComboBox()
        self.nic_model.addItem("Automatic (best for this guest)", None)
        self.nic_model.setItemData(0, "e1000 for very old guests, e1000e for Windows, VirtIO for Linux", Qt.ToolTipRole)
        for n in ("virtio", "e1000e", "e1000", "vmxnet3"):
            self.nic_model.addItem(n, n)
        self.disk_fmt = QComboBox()
        self.disk_fmt.addItem("Automatic (qcow2 on NFS/file storage)", None)
        self.disk_fmt.setItemData(0, "qcow2 on NFS and directory storage so snapshots work; the native format elsewhere", Qt.ToolTipRole)
        self.disk_fmt.addItem("raw (faster on NFS, but no snapshots)", "raw")
        self.hv_nic = QComboBox()
        self.hv_nic.addItem("Automatic (legacy adapter for old guests)", None)
        self.hv_nic.addItem("Synthetic (needs integration services)", False)
        self.hv_nic.addItem("Legacy (works without drivers, 100 Mbit)", True)
        self.dest_banner = Banner()
        for c in (self.dst_combo, self.node_combo, self.storage_combo, self.bridge_combo, self.disk_bus, self.nic_model, self.hv_nic,
                  self.disk_fmt):
            c.setMinimumWidth(200)
            c.setMinimumContentsLength(16)
            c.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)

        self.dest_form = f1 = QFormLayout()
        f1.setVerticalSpacing(10)
        f1.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        f1.setRowWrapPolicy(QFormLayout.WrapAllRows)
        f1.setVerticalSpacing(6)
        f1.addRow("Destination", self.dst_combo)
        f1.addRow("Node", self.node_combo)
        f1.addRow("Storage", self.storage_combo)
        f1.addRow("Network bridge", self.bridge_combo)
        f1.addRow("Name on destination", self.new_name)
        f1.addRow("Disk bus", self.disk_bus)
        f1.addRow("Network card", self.nic_model)
        f1.addRow("Network adapter", self.hv_nic)
        f1.addRow("Disk format", self.disk_fmt)
        left = QWidget()
        left.setLayout(f1)

        # Windows performance profile (Proxmox, Windows guests)
        self.win_on = QCheckBox("Apply the Windows performance profile")
        self.win_on.setChecked(True)
        self.win_cpu = QComboBox()
        self.win_cpu.addItem("x86-64-v2-AES (live-migratable everywhere)", "x86-64-v2-AES")
        self.win_cpu.addItem("x86-64-v3 (newer CPUs)", "x86-64-v3")
        self.win_cpu.addItem("host (fastest, same-CPU migration only)", "host")
        self.win_onboot = QCheckBox("Start at boot")
        self.win_onboot.setChecked(True)
        self.win_tpm = QCheckBox("Add TPM 2.0 (UEFI VMs only)")
        self.win_virtio = QCheckBox("Prepare VirtIO drivers (ISO + temporary disk)")
        self.win_virtio.setChecked(True)
        self.win_note = QLabel()
        self.win_note.setObjectName("muted")
        self.win_note.setWordWrap(True)
        self.win_cpu.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.win_cpu.setMinimumContentsLength(18)
        cpu_row = QHBoxLayout()
        cpu_row.addWidget(QLabel("CPU type"))
        cpu_row.addWidget(self.win_cpu, 1)
        wbox = QWidget()
        wl = QVBoxLayout(wbox)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.addWidget(self.win_on)
        wl.addLayout(cpu_row)
        for cb in (self.win_onboot, self.win_tpm, self.win_virtio):
            wl.addWidget(cb)
        wl.addWidget(self.win_note)
        self.win_on.toggled.connect(lambda on: [w.setEnabled(on) for w in (self.win_cpu, self.win_onboot, self.win_tpm, self.win_virtio)])
        self.win_card = card(wbox, title="Windows on Proxmox", icon_name="zap")

        self.keep_mac = QCheckBox("Keep the same MAC addresses")
        self.keep_mac.setChecked(True)
        self.shutdown = QCheckBox("Shut down the source VM if it is running")
        self.checksum = QCheckBox("Extra checksum on the ESXi host itself (needs SSH to ESXi)")
        self.verify_conv = QCheckBox("Verify copy and VHDX with SHA-256 (slower)")
        self.verify_conv.setChecked(True)
        self.boot_test = QCheckBox("Start the new VM afterwards and check it boots")
        self.boot_test.setChecked(True)
        self.rollback = QCheckBox("If anything fails, remove the half-built VM")
        self.rollback.setChecked(True)
        self.keep_partial = QCheckBox("…but keep finished disks so a failed migration can be resumed")
        self.keep_partial.setChecked(True)
        self.keep_staging = QCheckBox("Keep the temporary disk copies on the Proxmox node")
        self.used_size = QCheckBox("Check space against real usage instead of full disk size")
        self.direct = QCheckBox("Read disks straight from the ESXi host (faster)")
        self.direct.setChecked(True)
        self.direct.setToolTip("vCenter issues a one-time ticket so the Proxmox node reads each disk from the ESXi host that "
                               "holds it. If the node can't reach the host, Ferry copies through vCenter instead.")
        self.fast = QCheckBox("Fast verify (skip reading the disk back)")
        self.fast.setToolTip("Saves one or two full passes over each disk. The size and the SHA-256 of the stream are still "
                             "checked, but the stored disk is not read back and compared.")
        self.limit = QSpinBox()
        self.limit.setRange(0, 10000)
        self.limit.setSingleStep(10)
        self.limit.setSuffix(" MB/s")
        self.limit.setSpecialValueText("no limit")
        self.limit_row = QWidget()
        lr = QHBoxLayout(self.limit_row)
        lr.setContentsMargins(0, 0, 0, 0)
        lr.addWidget(QLabel("Bandwidth limit"))
        lr.addWidget(self.limit)
        lr.addStretch()
        self.margin = QSpinBox()
        self.margin.setRange(0, 100)
        self.margin.setValue(10)
        self.margin.setSuffix(" %")
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("Free-space safety margin"))
        mrow.addWidget(self.margin)
        mrow.addStretch()
        self.verify_note = QLabel()
        self.verify_note.setObjectName("muted")
        self.verify_note.setWordWrap(True)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        for cb in (self.keep_mac, self.shutdown, self.direct, self.checksum, self.verify_conv, self.fast, self.boot_test,
                   self.rollback, self.keep_partial, self.keep_staging, self.used_size):
            rl.addWidget(cb)
        rl.addLayout(mrow)
        rl.addWidget(self.limit_row)
        rl.addWidget(self.verify_note)
        rl.addStretch()

        w = QWidget()
        g = QGridLayout(w)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(18)
        g.setVerticalSpacing(14)
        g.setContentsMargins(2, 2, 2, 12)  # room for the card shadows
        g.addWidget(self.dest_banner, 0, 0, 1, 2)
        g.addWidget(card(left, title="Where to", icon_name="server"), 1, 0, 1, 1, Qt.AlignTop)  # row/col span 1
        rc = QWidget()
        rcl = QVBoxLayout(rc)
        rcl.setContentsMargins(0, 0, 0, 0)
        rcl.setSpacing(14)
        rcl.addWidget(card(right, title="Options", icon_name="shield"))
        rcl.addWidget(self.win_card)
        rcl.addStretch()
        g.addWidget(rc, 1, 1)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        g.setRowStretch(2, 1)
        self._dest_type = None
        scroll = QScrollArea()
        scroll.setWidget(w)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; } QScrollArea > QWidget > QWidget { background: transparent; }")
        return scroll

    def _apply_dest_type(self, t):
        """Show the fields that make sense for this source/destination pair."""
        self._dest_type = t
        src_t = self.endpoints[self.src_combo.currentData()].type if self.src_combo.currentData() in self.endpoints else ""
        f = self.dest_form
        is_px, is_hv = t == "proxmox", t == "hyperv"
        f.setRowVisible(self.node_combo, is_px)
        f.setRowVisible(self.disk_bus, is_px)
        f.setRowVisible(self.nic_model, is_px)
        f.setRowVisible(self.hv_nic, is_hv)
        if is_hv:
            uefi = bool(self.spec and self.spec.firmware.value == "uefi")
            item = self.hv_nic.model().item(2)  # "Legacy"
            if item is not None:
                item.setEnabled(not uefi)
            if uefi and self.hv_nic.currentIndex() == 2:
                self.hv_nic.setCurrentIndex(0)
        f.setRowVisible(self.disk_fmt, is_px)
        is_win = bool(self.spec and self.spec.os_family == OSFamily.WINDOWS)
        self.win_card.setVisible(is_px and is_win)
        if is_px and is_win:
            ost = windows_ostype(self.spec.guest_id)
            ok = virtio_supported(self.spec.guest_id)
            self.win_virtio.setVisible(ok)
            self.win_tpm.setVisible(self.spec.firmware.value == "uefi")
            self.win_note.setText(
                f"Detected {self.spec.guest_id or 'Windows'} → Proxmox OS type {ost}. The profile sets the OS type, guest agent, "
                "fixed memory (no ballooning), discard + SSD emulation and the CPU type. Disks stay on SATA and the network on "
                "e1000e so Windows boots without new drivers. "
                + ("After migration, install the guest tools from the CD in Windows, then use 'Switch to VirtIO' on the "
                   "History page for full speed." if ok else
                   "VirtIO isn't offered for this Windows version (current drivers need Windows 10/11 or Server 2016+)."))
        # hiding form rows doesn't tell the parents their size changed: without this the card keeps the
        # height it had with every row visible
        x = f.parentWidget()
        while x is not None and x is not self:
            x.updateGeometry()
            x = x.parentWidget()
        f.labelForField(self.storage_combo).setText("Volume" if is_hv else "Storage")
        f.labelForField(self.bridge_combo).setText("Virtual switch" if is_hv else "Network bridge")
        self.keep_staging.setVisible(is_px)
        self.checksum.setVisible(is_px and src_t == "vmware")
        self.direct.setVisible(is_px and src_t == "vmware")
        self.fast.setVisible(is_px)
        self.limit_row.setVisible(is_px and src_t == "vmware")
        self.verify_conv.setVisible(is_hv)
        if is_hv:
            note = ("Every disk is streamed through this computer to the Hyper-V host over SMB, then Windows converts it to VHDX. "
                    "The SHA-256 of what was read from the source is compared with the file on the host and with the VHDX content.")
        elif src_t == "esxssh":
            note = ("Every disk is streamed from the ESX host through this computer to the Proxmox node. Its SHA-256 is "
                    "checked against the stored disk afterwards, unless you choose fast verify.")
        else:
            note = ("The Proxmox node downloads each disk itself (from the ESXi host when it can), taking a SHA-256 "
                    "while copying. Then the stored disk is read back and checked against it, unless you choose fast verify. "
                    "On LVM-thin and ZFS storage the disk goes straight into the volume with no staging copy.")
        self.verify_note.setText(note)

    def _load_dest(self, node=None):
        name = self.dst_combo.currentData()
        if not name or self.running:
            return
        ep = self.endpoints[name]
        self._apply_dest_type(ep.type)
        self.storage_combo.clear()
        if node is None:
            self.node_combo.clear()
        if not self._route_ok():
            s_t = self.endpoints[self.src_combo.currentData()].type
            self.dest_banner.show_msg("warn", f"{cfg.TYPE_LABELS[s_t]} → {cfg.TYPE_LABELS[ep.type]} isn't supported yet.")
        else:
            self.dest_banner.show_msg("info", f"Reading nodes, storage and networks from {name}…")
        self._update_nav()
        workers.start(job_dest_info, ep, node, on_done=self._show_dest,
                      on_error=lambda e: self.dest_banner.show_msg("fail", f"Could not read the destination. {e}"))

    def _show_dest(self, res):
        t, pools, bridges, nodes, node = res
        if self.dest_banner.objectName() == "banner_info":
            self.dest_banner.hide()
        if t == "proxmox":
            self.node_combo.clear()
            for n in nodes:
                free = n.get("mem_free", n["mem_total"] - n["mem_used"])
                self.node_combo.addItem(f"{n['name']}  ·  {n['status']}  ·  {n['cpus']} CPUs  ·  "
                                        f"{human(free)} RAM free of {human(n['mem_total'])}", n["name"])
            self.node_combo.setCurrentIndex(max(0, self.node_combo.findData(node)))
        self.storage_combo.clear()
        for p in sorted(pools, key=lambda p: -p.free_bytes):
            kind = f"  ·  {p.kind}" if p.kind else ""
            self.storage_combo.addItem(f"{p.name}{kind}{'  ·  shared' if p.shared else ''}  ·  "
                                       f"{human(p.free_bytes)} free of {human(p.total_bytes)}", p.name)
        cur = self.bridge_combo.currentText()
        self.bridge_combo.clear()
        self.bridge_combo.addItems(bridges or (["vmbr0"] if t == "proxmox" else []))
        if cur and self.bridge_combo.findText(cur) >= 0:
            self.bridge_combo.setCurrentText(cur)
        self._update_nav()

    def _options(self) -> Options:
        is_hv = self._dest_type == "hyperv"
        return Options(
            storage=self.storage_combo.currentData() or "",
            bridge=self.bridge_combo.currentText().strip() or ("" if is_hv else "vmbr0"),
            node=None if is_hv else self.node_combo.currentData(),
            new_name=(self.new_name.text().strip() or None) if self.spec and self.new_name.text().strip() != self.spec.name else None,
            disk_bus=None if is_hv else self.disk_bus.currentData(),
            nic_model=None if is_hv else self.nic_model.currentData(),
            legacy_nic=self.hv_nic.currentData() if is_hv else None,
            keep_mac=self.keep_mac.isChecked(),
            shutdown=self.shutdown.isChecked(),
            keep_staging=self.keep_staging.isChecked() and not is_hv,
            margin=self.margin.value() / 100,
            use_used_size=self.used_size.isChecked(),
            checksum=self.checksum.isChecked() and self.checksum.isVisible(),
            verify_converted=self.verify_conv.isChecked(),
            boot_test=self.boot_test.isChecked(),
            rollback_on_fail=self.rollback.isChecked(),
            keep_partial=self.keep_partial.isChecked(),
            direct_esxi=self.direct.isChecked(),
            fast_verify=self.fast.isChecked() and not is_hv,
            limit_mbps=self.limit.value() if not is_hv else 0,
            disk_format=None if is_hv else self.disk_fmt.currentData(),
            win=None if (is_hv or not self.win_on.isChecked()) else WinProfile(
                enabled=True, cpu_type=self.win_cpu.currentData(), onboot=self.win_onboot.isChecked(),
                add_tpm=self.win_tpm.isChecked() and self.win_tpm.isVisible(),
                prepare_virtio=self.win_virtio.isChecked() and self.win_virtio.isVisible()),
        )

    def _route_ok(self) -> bool:
        s, d = self.src_combo.currentData(), self.dst_combo.currentData()
        return bool(s and d) and s in self.endpoints and d in self.endpoints and \
            (self.endpoints[s].type, self.endpoints[d].type) in SUPPORTED_ROUTES

    # ============================ step 3: checks ============================
    def _build_checks(self):
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.check_banner = Banner()
        self.check_table = checks_table()
        self.recheck = set_icon(QPushButton("Run checks again"), "refresh")
        self.recheck.clicked.connect(self._run_checks)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.summary)
        lay.addWidget(self.check_banner)
        lay.addWidget(self.check_table, 1)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.recheck)
        lay.addLayout(row)
        self.checks_passed = False
        return card(w, title="Pre-flight checks", icon_name="shield")

    def _run_checks(self):
        self.checks_passed = False
        self.check_table.setRowCount(0)
        self.recheck.setEnabled(False)
        self.check_banner.show_msg("info", "Checking the source VM, destination space, staging space and tools…")
        self._update_nav()
        workers.start(job_plan, self.endpoints[self.src_combo.currentData()], self.endpoints[self.dst_combo.currentData()],
                      self.spec.name, self._options(), on_done=self._checks_done, on_error=self._checks_error)

    def _checks_error(self, e):
        self.recheck.setEnabled(True)
        self.check_banner.show_msg("fail", f"Checks could not run. {e}")

    def _checks_done(self, res):
        spec, pf = res
        self.recheck.setEnabled(True)
        fill_checks(self.check_table, pf.checks)
        self.checks_passed = pf.passed
        if pf.passed:
            self.check_banner.show_msg("ok", "All checks passed. Ready to migrate.")
        else:
            n = sum(1 for c in pf.checks if c.status == "fail")
            self.check_banner.show_msg("fail", f"{n} check(s) failed. Fix the items marked in red, then run the checks again.")
        self._update_nav()

    # ============================ step 4: run ============================
    def _build_run(self):
        self.stage_lbl = QLabel("Ready")
        self.stage_lbl.setObjectName("sectiontitle")
        self.stage_lbl.setTextFormat(Qt.PlainText)
        self.pct_lbl = QLabel("")
        self.pct_lbl.setObjectName("bigstat")
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar_lbl = QLabel("")
        self.bar_lbl.setObjectName("muted")
        self.bar_lbl.setTextFormat(Qt.PlainText)
        self.run_banner = Banner()
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setObjectName("log")
        self.result_table = table(["Disk", "Size", "Volume / file", "Size", "Copy hash", "Final disk", "Time"], stretch_col=2)
        self.result_table.hide()
        self.cancel_btn = QPushButton("Cancel migration")
        self.cancel_btn.setObjectName("danger")
        set_icon(self.cancel_btn, "stop")
        self.cancel_btn.clicked.connect(self._cancel)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.cancel_btn)

        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        head = QHBoxLayout()
        hc = QVBoxLayout()
        hc.setSpacing(2)
        hc.addWidget(subhead("Now"))
        hc.addWidget(self.stage_lbl)
        head.addLayout(hc, 1)
        head.addWidget(self.pct_lbl, 0, Qt.AlignBottom)
        lay.addLayout(head)
        lay.addWidget(self.bar)
        lay.addWidget(self.bar_lbl)
        lay.addWidget(self.run_banner)
        lay.addWidget(self.result_table)
        lay.addSpacing(4)
        lay.addWidget(subhead("Activity"))
        lay.addWidget(self.log, 1)
        lay.addLayout(row)
        return card(w)

    def _start(self):
        vm = self.spec.name
        dst = self.dst_combo.currentData()
        msg = (f"Migrate '{vm}' to {dst} ({self.storage_combo.currentData()})?\n\n"
               "The source VM must stay powered off during the copy. The source itself is not changed.")
        if QMessageBox.question(self, "Start migration", msg) != QMessageBox.Yes:
            return False
        self._launch(self.endpoints[self.src_combo.currentData()], self.endpoints[dst], vm, self._options(),
                     f"Starting migration of {vm} → {dst}")
        return True

    def _launch(self, src_ep, dst_ep, vm, opt, first_line):
        self.running = True
        self.log.clear()
        self.result_table.hide()
        self.run_banner.hide()
        self.bar.setValue(0)
        self.bar_lbl.setText("")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self._speed = None
        self._log(first_line, "info")
        self.task = workers.start(job_migrate, src_ep, dst_ep, vm, opt,
                                  on_done=self._migrate_done, on_error=self._migrate_error, with_events=True)
        s = self.task.signals
        s.log.connect(self._log)
        s.stage.connect(self._stage)
        s.progress.connect(self._progress)

    def resume(self, report: dict) -> bool:
        """Continue a failed migration from the disk that failed (History → Resume)."""
        from ..migrate import options_from_dict

        if self.running:
            QMessageBox.information(self, "Busy", "A migration is already running.")
            return False
        src_ep, dst_ep = self.endpoints.get(report.get("source")), self.endpoints.get(report.get("dest_endpoint"))
        if not src_ep or not dst_ep:
            QMessageBox.warning(self, "Connection missing", "The source or destination connection of this migration "
                                                            "no longer exists.")
            return False
        done = {str(d.get("index", i)): d for i, d in enumerate(report.get("disks", [])) if d.get("verified")}
        msg = (f"Resume migrating '{report['vm']}' to {report['destination']}?\n\n{len(done)} finished disk(s) are kept; "
               "Ferry continues with the rest, using the same options as before.")
        if QMessageBox.question(self, "Resume migration", msg) != QMessageBox.Yes:
            return False
        opt = options_from_dict(report.get("options") or {})
        opt.resume = {"vmid": report["vmid"], "done": done}
        self.stack.setCurrentIndex(3)
        self.steps.set(3)
        self._launch(src_ep, dst_ep, report["vm"], opt, f"Resuming migration of {report['vm']} → {report['destination']}")
        self._update_nav()
        return True

    def _log(self, msg, level="info"):
        prefix = {"ok": "✔ ", "error": "✘ ", "warn": "! "}.get(level, "• ")
        self.log.appendPlainText(f"{time.strftime('%H:%M:%S')}  {prefix}{msg}")

    def _stage(self, text):
        self.stage_lbl.setText(text)
        self._log(text)
        if not text.startswith("Copying"):
            self.bar.setRange(0, 0)  # busy indicator for steps without byte progress
            self.bar_lbl.setText("")
            self.pct_lbl.setText("")

    def _progress(self, label, done, total):
        self.bar.setRange(0, 1000)
        self.bar.setValue(int(1000 * done / total) if total else 0)
        now = time.time()
        if self._speed is None or done < self._speed[1]:
            self._speed = (now, done, 0.0)
        t0, d0, rate = self._speed
        if now - t0 >= 4:
            rate = (done - d0) / (now - t0)
            self._speed = (now, done, rate)
        eta = f" · about {int((total - done) / rate / 60) + 1} min left" if rate > 0 and done < total else ""
        spd = f" · {human(rate)}/s" if rate > 0 else ""
        self.bar_lbl.setText(f"{label}: {human(done)} of {human(total)}{spd}{eta}")
        self.pct_lbl.setText(f"{int(100 * done / total) if total else 0}%")

    def _cancel(self):
        if self.task and QMessageBox.question(self, "Cancel", "Stop the migration? The half-built VM will be removed.") == QMessageBox.Yes:
            self.task.cancel()
            self.cancel_btn.setEnabled(False)
            self._log("Cancelling…", "warn")

    def _migrate_error(self, e):
        self.running = False
        self.bar.setRange(0, 1000)
        self.cancel_btn.hide()
        self.run_banner.show_msg("fail", f"Migration stopped: {e}")
        self._update_nav()

    def _migrate_done(self, rep):
        self.running = False
        self.bar.setRange(0, 1000)
        self.cancel_btn.hide()
        if rep.result == "success":
            self.bar.setValue(1000)
            self.stage_lbl.setText("Done")
            self.pct_lbl.setText("100%")
            total = sum(d.size for d in rep.disks)
            self.bar_lbl.setText(f"{len(rep.disks)} disk(s), {human(total)} copied and verified")
            where = f"VM {rep.vmid}" if isinstance(rep.vmid, int) else f"Hyper-V VM in {rep.vmid}"
            extra = (" Next: in Windows run virtio-win-guest-tools.exe from the CD drive, then use 'Switch to VirtIO' on the History page."
                     if rep.virtio == "prepared" else "")
            self.run_banner.show_msg("ok", f"{rep.vm} migrated as {where} and verified. Boot test: {rep.boot}.{extra}")
        elif rep.result == "cancelled":
            self.stage_lbl.setText("Cancelled")
            self.run_banner.show_msg("warn", "Migration cancelled. " + ("The half-built VM was removed." if self.rollback.isChecked() else ""))
        else:
            self.stage_lbl.setText("Failed")
            self.run_banner.show_msg("fail", f"Migration failed: {rep.error}")
        yn = lambda v: cell("—", MUTED) if v is None else (badge("yes", "ok") if v else badge("NO", "fail"))  # noqa: E731
        t = self.result_table
        t.setRowCount(0)
        for d in rep.disks:
            r = t.rowCount()
            t.insertRow(r)
            for c, it in enumerate([cell(d.label, bold=True), cell(human(d.size)), cell(d.volume or "—"), yn(d.size_match),
                                    yn(d.checksum_match), yn(d.compare_identical), cell(f"{d.seconds:.0f} s")]):
                t.setItem(r, c, it)
        t.setVisible(bool(rep.disks))
        t.setMaximumHeight(46 + 40 * len(rep.disks))
        self._log(f"Report saved: {rep.path}")
        self.finished.emit()
        self._update_nav()

    # ============================ navigation ============================
    def _goto(self, idx):
        self.stack.setCurrentIndex(idx)
        self.steps.set(idx)
        if idx == 1 and self.spec:
            if not self.new_name.text() or getattr(self, "_name_for", None) != self.spec.name:
                self.new_name.setText(self.spec.name)
                self._name_for = self.spec.name
            if self.storage_combo.count() == 0:
                self._load_dest()
            else:
                self._apply_dest_type(self._dest_type)
        if idx == 2:
            vm = self.spec
            self.summary.setText(
                f"<b>{esc(vm.name)}</b> &nbsp;·&nbsp; {vm.cpus} vCPU · {human(vm.memory_mb * 1024**2)} RAM · {len(vm.disks)} disk(s), "
                f"{human(vm.total_provisioned)} · {vm.firmware.value.upper()}<br>"
                f"<span style='color:{MUTED}'>{esc(str(self.src_combo.currentData()))} → {esc(str(self.dst_combo.currentData()))}"
                f"{(' · ' + esc(str(self.node_combo.currentData()))) if self._dest_type == 'proxmox' else ''} · "
                f"{esc(str(self.storage_combo.currentData()))} · {esc(self.bridge_combo.currentText())}</span>")
            self._run_checks()
        self._update_nav()

    def _update_nav(self):
        i = self.stack.currentIndex()
        self.back.setVisible(i > 0)
        self.back.setEnabled(not self.running)
        self.next.setVisible(True)
        set_icon(self.next, {0: "arrow-right", 1: "shield", 2: "play", 3: "plus"}.get(i, "arrow-right"))
        self.next.setLayoutDirection(Qt.RightToLeft if i in (0,) else Qt.LeftToRight)
        if i == 0:
            self.next.setText("Next")
            self.next.setEnabled(self.spec is not None)
        elif i == 1:
            self.next.setText("Run checks")
            self.next.setEnabled(self.storage_combo.count() > 0 and self._route_ok() and bool(self.bridge_combo.currentText().strip()))
        elif i == 2:
            self.next.setText("Start migration")
            self.next.setEnabled(self.checks_passed)
        else:
            self.next.setText("New migration")
            self.next.setEnabled(True)
            self.next.setVisible(not self.running)
            self.back.setVisible(not self.running)

    def _back(self):
        if self.stack.currentIndex() > 0 and not self.running:
            self._goto(self.stack.currentIndex() - 1 if self.stack.currentIndex() < 3 else 2)

    def _next(self):
        i = self.stack.currentIndex()
        if i == 0 and self.spec:
            self._goto(1)
        elif i == 1:
            self._goto(2)
        elif i == 2 and self.checks_passed:
            self.stack.setCurrentIndex(3)
            self.steps.set(3)
            if not self._start():
                self.stack.setCurrentIndex(2)
                self.steps.set(2)
            self._update_nav()
        elif i == 3 and not self.running:
            self.spec = None
            self.vm_table.clearSelection()
            self._load_vms()
            self._goto(0)
