"""Migrate page: a four-step flow — choose VM, destination, checks, migrate."""

from __future__ import annotations

import time
from html import escape as esc

from PySide6.QtCore import QDateTime, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QDateTimeEdit, QFileDialog, QFrame, QScrollArea, QCheckBox, QComboBox, QFormLayout, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from .. import config as cfg
from ..connectors import connect
from ..legal import DISCLAIMER
from ..migrate import Options, plan, run
from ..preflight import FAIL, OK, WARN, Check, PreflightResult, identity_checks
from ..models import OSFamily, VMSpec, human
from ..winopt import WinProfile, virtio_supported, windows_ostype
from . import workers
from .style import GREEN, MUTED, RED
from .icons import icon
from .textsafe import plain_tip
from .widgets import Banner, Stepper, badge, card, cell, checks_table, fill_checks, page_header, set_icon, subhead, table

SUPPORTED_ROUTES = {("vmware", "proxmox"), ("esxssh", "proxmox"), ("vmware", "hyperv"), ("esxssh", "hyperv"),
                    ("proxmox", "hyperv")}                       # a Proxmox VM to Hyper-V: since 1.0 alpha 3
SOURCE_TYPES = tuple(s for s in ("vmware", "esxssh", "proxmox") if any(a == s for a, _ in SUPPORTED_ROUTES))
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


def job_plan_batch(src_ep, dst_ep, vms, opt):
    """Pre-flight checks for several VMs over one pair of connections. Returns [(name, spec | None, PreflightResult)]
    plus the free bytes of the target storage (None if unknown)."""
    from ..trust import TrustError

    out = []
    with connect(src_ep) as src, connect(dst_ep) as dst:
        for vm in vms:
            try:
                spec, pf = plan(src, dst, vm, opt)
            except TrustError:
                raise
            except Exception as e:  # noqa: BLE001  (one broken VM must not hide the others)
                spec, pf = None, PreflightResult([Check("Checks", FAIL, f"could not run: {type(e).__name__}: {e}"[:300])])
            out.append((vm, spec, pf))
        free = None
        try:
            free = next((p.free_bytes for p in dst.storage() if p.name == opt.storage), None)
        except Exception:  # noqa: BLE001
            pass
    return out, free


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
        self.batch: list[VMSpec] = []          # the selected VMs (one = a normal single migration)
        self.batch_ok: list[str] = []          # names that passed the checks
        self.queue: list[str] = []             # still to run
        self.results: list[tuple] = []         # (name, result, detail)
        self._run_skipped: list[str] = []      # left out at the checks in the batch that is running
        self._in_batch = False
        self._stop_batch = False
        self._wait_until = None
        self._speed = None
        self._current = ""
        self._gens: dict[str, int] = {}        # newest request per kind; older answers are dropped (audit H4)
        self._skipped: list[str] = []          # chosen VMs that failed the checks, for the batch summary
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick_wait)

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

    def _ticket(self, kind: str):
        """A check for 'is this still the newest request of its kind?'. An answer that arrives after the user
        chose another source, destination or VM must not be shown or acted on."""
        self._gens[kind] = n = self._gens.get(kind, 0) + 1
        return lambda: self._gens.get(kind) == n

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
        self.export_btn = set_icon(QPushButton("Export list…"), "folder")
        self.export_btn.setToolTip("Save an Excel sheet of these VMs with sizes, readiness, what to fix first and an "
                                   "estimated copy time: your planning sheet for migration waves.")
        self.export_btn.clicked.connect(self._export)
        top.addWidget(self.export_btn)
        top.addStretch()
        top.addWidget(self.search)

        self.vm_table = table(["VM", "State", "vCPU", "Memory", "Firmware", "Disks", "Size", "Used", "Notes"], stretch_col=8)
        self.vm_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.vm_table.itemSelectionChanged.connect(self._vm_selected)
        self.sel_lbl = QLabel("Select one VM, or hold Ctrl / Shift to select several and migrate them as a batch.")
        self.sel_lbl.setObjectName("hint")
        self.vm_table.doubleClicked.connect(lambda *_: None if self._is_batch() else self._next())
        self.choose_banner = Banner()

        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(top)
        lay.addWidget(self.choose_banner)
        lay.addWidget(self.vm_table, 1)
        lay.addWidget(self.sel_lbl)
        return card(w)

    def _export(self):
        if not self.vms:
            return
        from .. import inventory, xlsx

        chosen = self.batch if len(self.batch) > 1 else self.vms
        name = f"ferry-inventory-{self.src_combo.currentData() or 'vms'}.xlsx".replace(" ", "-")
        path, _ = QFileDialog.getSaveFileName(self, "Export VM list", name, "Excel workbook (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            r = inventory.rows(chosen)
            xlsx.write(path, "Inventory", r, inventory.WIDTHS, bold_rows=(0, len(r) - 1))
            self.choose_banner.show_msg("ok", f"Saved {len(chosen)} VMs to {path}")
        except (OSError, ValueError) as e:
            self.choose_banner.show_msg("fail", f"Could not save the file. {e}")

    def set_endpoints(self, endpoints: dict[str, cfg.Endpoint]):
        self.endpoints = endpoints
        cur_src, cur_dst = self.src_combo.currentData(), self.dst_combo.currentData()
        for combo, types, cur in ((self.src_combo, SOURCE_TYPES, cur_src),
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
        elif self.src_combo.count() == 0:
            self.vm_table.setRowCount(0)
            self.vms = []
            self.choose_banner.show_msg("info", "Add a source on the Connections page: a VMware connection (vCenter, ESXi "
                                                "or ESX 3.x), or a Proxmox cluster whose VMs go to Hyper-V.")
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
        self._pick_destination()
        cur = self._ticket("vms")
        self._ticket("checks")                 # checks of a VM from the previous list no longer count
        self.checks_passed = False
        workers.start(job_list_vms, self.endpoints[name], on_done=lambda vms: cur() and self._show_vms(vms),
                      on_error=lambda e: cur() and self._vms_error(e))

    def _vms_error(self, e):
        self.refresh_btn.setEnabled(True)
        self.choose_banner.show_msg("fail", f"Could not read VMs. {e}")

    def _pick_destination(self):
        """Keep the chosen destination if this source can go there; else choose the first one it can."""
        s = self.src_combo.currentData()
        if s not in self.endpoints or self._route_ok():
            return
        for i in range(self.dst_combo.count()):
            d = self.dst_combo.itemData(i)
            if d in self.endpoints and (self.endpoints[s].type, self.endpoints[d].type) in SUPPORTED_ROUTES:
                self.dst_combo.blockSignals(True)
                self.dst_combo.setCurrentIndex(i)
                self.dst_combo.blockSignals(False)
                self.storage_combo.clear()          # read again for the new destination on the next step
                return

    def _show_vms(self, vms):
        self.refresh_btn.setEnabled(True)
        self.vms = sorted(vms, key=lambda v: v.name.lower())
        self.choose_banner.hide()
        t = self.vm_table
        t.setRowCount(0)
        from collections import Counter

        names = Counter(v.name for v in self.vms)
        for i, vm in enumerate(self.vms):
            t.insertRow(i)
            notes = "; ".join((["name used by more than one VM: rename one first"] if names[vm.name] > 1 else [])
                              + (["has snapshots"] if vm.has_snapshots else []) + vm.warnings)
            where = f"VM {vm.ident.partition('/')[2]} on {vm.ident.partition('/')[0]}" if vm.ident else ""
            vals = [cell(vm.name, data=i, bold=True), badge("running" if vm.power_state == "on" else ("off" if vm.power_state == "off" else vm.power_state),
                          "ok" if vm.power_state == "on" else "muted"), cell(vm.cpus),
                    cell(human(vm.memory_mb * 1024**2)), cell(vm.firmware.value.upper()), cell(len(vm.disks)),
                    cell(human(vm.total_provisioned)), cell(human(vm.total_used)),
                    (badge(notes, "warn") if notes else cell(where, MUTED))]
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
        rows = sorted(r.row() for r in self.vm_table.selectionModel().selectedRows() if not self.vm_table.isRowHidden(r.row()))
        self.batch = [self.vms[self.vm_table.item(r, 0).data(Qt.UserRole)] for r in rows]
        self.spec = self.batch[0] if self.batch else None
        if len(self.batch) > 1:
            total = sum(v.total_provisioned for v in self.batch)
            self.sel_lbl.setText(f"{len(self.batch)} VMs selected, {human(total)} in total. They are migrated one after another "
                                 "with the same destination settings.")
        else:
            self.sel_lbl.setText("Select one VM, or hold Ctrl / Shift to select several and migrate them as a batch.")
        self._update_nav()

    def _is_batch(self) -> bool:
        return len(self.batch) > 1

    def _win_ref(self):
        """The VM the Windows card describes: the first Windows VM of the selection."""
        return next((v for v in self.batch if v.os_family == OSFamily.WINDOWS), None)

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
        self.disk_fmt.addItem("Automatic (qcow2 on NFS)", None)
        self.disk_fmt.setItemData(0, "qcow2 on NFS and directory storage so snapshots work; the native format elsewhere", Qt.ToolTipRole)
        self.disk_fmt.addItem("raw (faster, no VM snapshots)", "raw")
        from .. import prefs

        i = self.disk_fmt.findData(prefs.get("disk_format"))
        self.disk_fmt.setCurrentIndex(max(i, 0))
        self.fmt_hint = QLabel()
        self.fmt_hint.setObjectName("hint")
        self.fmt_hint.setWordWrap(True)
        self.fmt_box = QWidget()
        fb = QVBoxLayout(self.fmt_box)
        fb.setContentsMargins(0, 0, 0, 0)
        fb.setSpacing(4)
        fb.addWidget(self.disk_fmt)
        fb.addWidget(self.fmt_hint)
        self.disk_fmt.currentIndexChanged.connect(self._fmt_changed)
        self._fmt_changed(remember=False)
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
        f1.addRow("Disk format", self.fmt_box)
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
        self.keep_sockets = QCheckBox("Keep the source's CPU socket layout")
        self.keep_sockets.setToolTip("Off (recommended): one socket with all the vCPUs as cores. VMware's socket count means "
                                     "nothing on Proxmox. Tick it only for software licensed per socket; NUMA is then "
                                     "turned on.")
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
                   self.rollback, self.keep_partial, self.keep_staging, self.used_size, self.keep_sockets):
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
        f.setRowVisible(self.fmt_box, is_px)
        ref = self._win_ref()
        is_win = ref is not None
        self.win_card.setVisible(is_px and is_win)
        if is_px and is_win:
            ost = windows_ostype(ref.guest_id)
            ok = virtio_supported(ref.guest_id)
            self.win_virtio.setVisible(ok)
            self.win_tpm.setVisible(ref.firmware.value == "uefi")
            self.win_note.setText(
                f"Detected {ref.guest_id or 'Windows'} → Proxmox OS type {ost}. The profile sets the OS type, guest agent, "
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
        self.keep_sockets.setVisible(is_px)
        self.limit_row.setVisible(is_px and src_t == "vmware")
        self.verify_conv.setVisible(is_hv)
        if is_hv and src_t == "proxmox":
            note = ("Every disk is read on the VM's Proxmox node through a read-only export, streamed through this computer "
                    "to the Hyper-V host over SMB, then converted to VHDX. The SHA-256 of what was read is compared with "
                    "the VHDX content. The VM on Proxmox is not changed or deleted.")
        elif is_hv:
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
        cur = self._ticket("dest")
        self._ticket("checks")
        self.checks_passed = False
        workers.start(job_dest_info, ep, node, on_done=lambda res: cur() and self._show_dest(res),
                      on_error=lambda e: cur() and self.dest_banner.show_msg("fail", f"Could not read the destination. {e}"))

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

    # isHidden(), not isVisible(): _options() runs while the Destination page is off screen, and isVisible() is
    # false for every widget on a page that isn't showing (audit H5)
    def _options(self) -> Options:
        is_hv = self._dest_type == "hyperv"
        return Options(
            storage=self.storage_combo.currentData() or "",
            bridge=self.bridge_combo.currentText().strip() or ("" if is_hv else "vmbr0"),
            node=None if is_hv else self.node_combo.currentData(),
            new_name=None if self._is_batch() else (
                (self.new_name.text().strip() or None) if self.spec and self.new_name.text().strip() != self.spec.name else None),
            disk_bus=None if is_hv else self.disk_bus.currentData(),
            nic_model=None if is_hv else self.nic_model.currentData(),
            legacy_nic=self.hv_nic.currentData() if is_hv else None,
            keep_mac=self.keep_mac.isChecked(),
            shutdown=self.shutdown.isChecked(),
            keep_staging=self.keep_staging.isChecked() and not is_hv,
            margin=self.margin.value() / 100,
            use_used_size=self.used_size.isChecked(),
            checksum=self.checksum.isChecked() and not self.checksum.isHidden(),
            verify_converted=self.verify_conv.isChecked(),
            boot_test=self.boot_test.isChecked(),
            rollback_on_fail=self.rollback.isChecked(),
            keep_partial=self.keep_partial.isChecked(),
            direct_esxi=self.direct.isChecked(),
            fast_verify=self.fast.isChecked() and not is_hv,
            limit_mbps=self.limit.value() if not is_hv else 0,
            keep_sockets=self.keep_sockets.isChecked() and not is_hv,
            disk_format=None if is_hv else self.disk_fmt.currentData(),
            win=None if (is_hv or self.win_card.isHidden() or not self.win_on.isChecked()) else WinProfile(
                enabled=True, cpu_type=self.win_cpu.currentData(), onboot=self.win_onboot.isChecked(),
                add_tpm=self.win_tpm.isChecked() and not self.win_tpm.isHidden(),
                prepare_virtio=self.win_virtio.isChecked() and not self.win_virtio.isHidden()),
        )

    def _fmt_changed(self, *_, remember: bool = True):
        raw = self.disk_fmt.currentData() == "raw"
        self.fmt_hint.setText("Faster for databases and small random writes. Proxmox can't take VM snapshots on NFS "
                              "with raw: back up with PBS instead." if raw else
                              "qcow2 on NFS, so VM snapshots work. On ZFS-backed storage it is copy-on-write twice, "
                              "which slows small random writes: choose raw for busy servers.")
        if remember:
            from .. import prefs

            prefs.put("disk_format", self.disk_fmt.currentData())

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
        self.later = QCheckBox("Start later, at")
        self.later.setToolTip("Ferry waits on the Migrate step and starts by itself. Keep Ferry open and this computer awake.")
        self.when = QDateTimeEdit()
        self.when.setDisplayFormat("ddd d MMM yyyy  HH:mm")
        self.when.setButtonSymbols(QDateTimeEdit.NoButtons)
        self.when.setMinimumWidth(210)
        self.when.setEnabled(False)
        self.later.toggled.connect(self._later_toggled)
        row = QHBoxLayout()
        row.addWidget(self.later)
        row.addWidget(self.when)
        row.addStretch()
        row.addWidget(self.recheck)
        lay.addLayout(row)
        self.checks_passed = False
        return card(w, title="Pre-flight checks", icon_name="shield")

    def _later_toggled(self, on):
        self.when.setEnabled(on)
        if on and self.when.dateTime() < QDateTime.currentDateTime():
            self.when.setDateTime(QDateTime.currentDateTime().addSecs(3600))
        self._update_nav()

    def _run_checks(self):
        self.checks_passed = False
        self.batch_ok = []
        self._skipped = []
        self.check_table.setRowCount(0)
        self.recheck.setEnabled(False)
        self._update_nav()
        cur = self._ticket("checks")
        opt = self._options()
        # a name that two source VMs share can't be migrated; clones that would keep one MAC get a warning
        twice, self._id_checks = identity_checks(self.batch, self.vms, opt.keep_mac)
        names = [v.name for v in self.batch if v.name not in twice]
        if not names:
            self.recheck.setEnabled(True)
            fill_checks(self.check_table, self._id_checks)
            self.check_banner.show_msg("fail", "Two VMs on the source share this name, so Ferry can't tell which one "
                                               "you mean. Rename one on the source, then refresh the list.")
            return
        src, dst = self.endpoints[self.src_combo.currentData()], self.endpoints[self.dst_combo.currentData()]
        err = lambda e: cur() and self._checks_error(e)  # noqa: E731
        if self._is_batch():
            self.check_banner.show_msg("info", f"Checking {len(names)} VMs: source, destination space, staging space and tools…")
            workers.start(job_plan_batch, src, dst, names, opt,
                          on_done=lambda res: cur() and self._batch_checks_done(res), on_error=err)
            return
        self.check_banner.show_msg("info", "Checking the source VM, destination space, staging space and tools…")
        workers.start(job_plan, src, dst, self.spec.name, opt, on_done=lambda res: cur() and self._checks_done(res),
                      on_error=err)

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

    def _batch_checks_done(self, res):
        results, free = res
        self.recheck.setEnabled(True)
        rows, need = [], 0
        for name, spec, pf in results:
            fails = [c for c in pf.checks if c.status == FAIL]
            warns = [c for c in pf.checks if c.status == WARN]
            if pf.passed:
                self.batch_ok.append(name)
                need += int((spec.total_provisioned if spec else 0) * (1 + self.margin.value() / 100))
                rows.append(Check(name, OK, "ready" + (f" ({len(warns)} warning(s))" if warns else "")))
            else:
                rows.append(Check(name, FAIL, f"skipped: {len(fails)} check(s) failed"))
            rows += [Check("      " + c.name, c.status, c.detail) for c in fails + warns]
        self._skipped = [v.name for v in self.batch if v.name not in self.batch_ok]
        rows = list(getattr(self, "_id_checks", [])) + rows
        if free is not None and need > free and len(self.batch_ok) > 1:
            rows.insert(0, Check("Space for the whole batch", WARN,
                                 f"the ready VMs need up to {human(need)} together, {self.storage_combo.currentData()} has "
                                 f"{human(free)} free: each VM is checked again before it starts, later ones may be skipped"))
        fill_checks(self.check_table, rows)
        self.checks_passed = bool(self.batch_ok)
        n, ok = len(self.batch), len(self.batch_ok)
        if ok == n:
            self.check_banner.show_msg("ok", f"All {n} VMs passed the checks. Ready to migrate.")
        elif ok:
            self.check_banner.show_msg("warn", f"{ok} of {n} VMs passed. Start now to migrate those {ok}, or fix the items marked "
                                               "in red and run the checks again.")
        else:
            self.check_banner.show_msg("fail", "No VM passed the checks. Fix the items marked in red, then run the checks again.")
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
        self.batch_table = table(["VM", "Status", "Details"], stretch_col=2)
        self.batch_table.setSelectionMode(QAbstractItemView.NoSelection)
        self.batch_head = subhead("Batch")
        self.batch_table.hide()
        self.batch_head.hide()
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
        lay.addWidget(self.batch_head)
        lay.addWidget(self.batch_table)
        lay.addWidget(self.result_table)
        lay.addSpacing(4)
        lay.addWidget(subhead("Activity"))
        lay.addWidget(self.log, 1)
        lay.addLayout(row)
        return card(w)

    def _start(self):
        dst = self.dst_combo.currentData()
        names = list(self.batch_ok) if self._is_batch() else [self.spec.name]
        when = self.when.dateTime() if self.later.isChecked() else None
        if when is not None and when <= QDateTime.currentDateTime():
            QMessageBox.information(self, "Start time has passed",
                                    f"The start time ({when.toString('ddd d MMM, HH:mm')}) is already over. Pick a "
                                    "new time, or untick 'Start later' to start now.")
            return
        what = f"'{names[0]}'" if len(names) == 1 else f"{len(names)} VMs, one after another,"
        from_px = self.endpoints[self.src_combo.currentData()].type == "proxmox"
        idents = {v.name: v.ident for v in self.batch if v.ident}
        listed = "\n".join(f"•  {n}: VM {idents[n].partition('/')[2]} on node {idents[n].partition('/')[0]}"
                           for n in names if n in idents)
        msg = (f"Migrate {what} to {dst} ({self.storage_combo.currentData()})"
               + (f", starting {when.toString('ddd d MMM, HH:mm')}" if when else "") + "?\n\n"
               + ((listed + "\n\n" if listed else "")
                  + ("A VM that is running is shut down on Proxmox first. " if self.shutdown.isChecked() else "")
                  + "Its disks are copied while it is off and a new VM is built on Hyper-V. The VM on Proxmox is not "
                    "changed or deleted: it stays there, switched off."
                  if from_px else
                  "A source VM must stay powered off while it is copied. The source itself is not changed.")
               + ("\n\nKeep Ferry open and this computer awake until then." if when else "")
               + "\n\n" + DISCLAIMER)
        if QMessageBox.question(self, "Start migration", msg) != QMessageBox.Yes:
            return False
        self._run_src, self._run_dst, self._run_opt = self.endpoints[self.src_combo.currentData()], self.endpoints[dst], self._options()
        self.queue, self.results = names, []
        self._run_skipped = list(self._skipped) if len(names) > 1 else []
        self._in_batch, self._stop_batch = len(names) > 1, False
        self.running = True
        self.log.clear()
        self.run_banner.hide()
        self.result_table.hide()
        self.pct_lbl.setText("")
        self.bar.setRange(0, 1000)
        self.bar.setValue(0)
        self.bar_lbl.setText("")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.batch_head.setVisible(self._in_batch)
        self.batch_table.setVisible(self._in_batch)
        if self._in_batch:
            t = self.batch_table
            t.setRowCount(0)
            for i, n in enumerate(names):
                t.insertRow(i)
                t.setItem(i, 0, cell(n, bold=True))
                t.setItem(i, 1, badge("waiting", "muted"))
                t.setItem(i, 2, cell(""))
            t.setMaximumHeight(46 + 40 * min(len(names), 5))
        if when:
            self._wait_until = when
            self.cancel_btn.setText("Cancel")
            self._tick_wait()
            self._timer.start()
        else:
            self._run_next()
        return True

    def _tick_wait(self):
        if self._wait_until is None:
            self._timer.stop()
            return
        left = QDateTime.currentDateTime().secsTo(self._wait_until)
        if left <= 0:
            self._timer.stop()
            self._wait_until = None
            self._run_next()
            return
        h, m, sec = left // 3600, left % 3600 // 60, left % 60
        self.stage_lbl.setText(f"Scheduled: starts {self._wait_until.toString('ddd d MMM, HH:mm')}")
        self.bar_lbl.setText(f"in {h} h {m:02d} min {sec:02d} s. Keep Ferry open and this computer awake.")

    def _batch_row(self, name, status, tone, detail=""):
        for r in range(self.batch_table.rowCount()):
            if self.batch_table.item(r, 0).text() == name:
                self.batch_table.setItem(r, 1, badge(status, tone))
                it = cell(detail)
                it.setToolTip(plain_tip(detail))
                self.batch_table.setItem(r, 2, it)
                self.batch_table.scrollToItem(self.batch_table.item(r, 0))
                return

    def _run_next(self):
        """Start the next VM of the queue, or finish."""
        if self._stop_batch:
            for n in self.queue:
                self._batch_row(n, "not started", "muted", "batch stopped")
                self.results.append((n, "not started", "batch stopped"))
            self.queue = []
        if not self.queue:
            self._batch_finished()
            return
        name = self.queue.pop(0)
        self.cancel_btn.setText("Stop batch" if self._in_batch else "Cancel migration")
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        if self._in_batch:
            done = len(self.results)
            self._batch_row(name, "running", "info", f"VM {done + 1} of {done + 1 + len(self.queue)}")
            self.run_banner.hide()
            self.result_table.hide()
        self._launch(self._run_src, self._run_dst, name, self._run_opt, f"Starting migration of {name} → {self._run_dst.name}",
                     keep_log=bool(self.results))

    def _batch_step(self, name, result, detail):
        """One VM of the queue ended (any way): record it and move on."""
        self.results.append((name, result, detail))
        if self._in_batch:
            tone = {"success": "ok", "cancelled": "warn", "boot failed": "warn"}.get(result, "fail")
            self._batch_row(name, {"success": "migrated", "cancelled": "cancelled", "boot failed": "boot failed"}
                            .get(result, "failed"), tone, detail)
        if result == "cancelled":
            self._stop_batch = True
        if self.queue or self._stop_batch:
            self.running = True
            QTimer.singleShot(300, self._run_next)
        else:
            self._batch_finished()

    def _batch_finished(self):
        self.running = False
        self.cancel_btn.hide()
        self.bar.setRange(0, 1000)
        if self._in_batch:
            ok = [n for n, r, _ in self.results if r == "success"]
            nobt = [n for n, r, _ in self.results if r == "boot failed"]
            bad = [n for n, r, _ in self.results if r not in ("success", "not started", "boot failed")]
            skipped = [n for n, r, _ in self.results if r == "not started"]
            self.stage_lbl.setText("Batch finished")
            self.result_table.hide()
            chosen = len(self.results) + len(self._run_skipped)
            text = f"{len(ok)} of {chosen} VMs migrated and verified."
            if self._run_skipped:
                text += f" Left out at the checks: {', '.join(self._run_skipped)}."
            if nobt:
                text += f" Copied but the boot test failed: {', '.join(nobt)}."
            if bad:
                text += f" Not migrated: {', '.join(bad)}."
            if skipped:
                text += f" Not started: {', '.join(skipped)}."
            text += " Details for each VM are on the History page."
            self.run_banner.show_msg("ok" if len(ok) == chosen else ("warn" if ok else "fail"), text)
            self._log(f"Batch finished: {len(ok)} migrated, {len(bad)} failed, {len(skipped)} not started", "ok" if not bad else "warn")
        self._in_batch = False
        self.finished.emit()
        self._update_nav()

    def _launch(self, src_ep, dst_ep, vm, opt, first_line, keep_log=False):
        self.running = True
        self._current = vm
        if keep_log:
            self.log.appendPlainText("")
        else:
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
               "Ferry continues with the rest, using the same options as before.\n\n" + DISCLAIMER)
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
        if self._wait_until is not None:          # still waiting for the scheduled time: nothing has started
            self._timer.stop()
            self._wait_until = None
            self.running = self._in_batch = False
            self.queue = []
            self.stage_lbl.setText("Ready")
            self.bar_lbl.setText("")
            self._goto(2)
            return
        q = ("Stop the batch? The VM being copied now is rolled back and the remaining VMs are not started."
             if self._in_batch else "Stop the migration? The half-built VM will be removed.")
        if self.task and QMessageBox.question(self, "Cancel", q) == QMessageBox.Yes:
            self._stop_batch = True
            self.task.cancel()
            self.cancel_btn.setEnabled(False)
            self._log("Cancelling…", "warn")

    def _migrate_error(self, e):
        self.running = False
        self.bar.setRange(0, 1000)
        self.cancel_btn.hide()
        self.run_banner.show_msg("fail", f"Migration stopped: {e}")
        self._log(f"Migration stopped: {e}", "error")
        if self._in_batch:
            self._batch_step(getattr(self, "_current", "?"), "failed", str(e)[:200])
            return
        self.finished.emit()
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
            notes = getattr(rep, "notes", None) or []
            if notes:
                extra += "\n• " + "\n• ".join(notes)
            self.run_banner.show_msg("ok", f"{rep.vm} migrated as {where} and verified. Boot test: {rep.boot}.{extra}")
        elif rep.result == "boot failed":
            self.bar.setValue(1000)
            self.stage_lbl.setText("Copied, boot test failed")
            where = f"VM {rep.vmid}" if isinstance(rep.vmid, int) else f"Hyper-V VM in {rep.vmid}"
            self.run_banner.show_msg("warn", f"{rep.vm} was copied to {where} and its disks verified, but the boot test "
                                             f"didn't pass ({rep.boot}). Check the VM's console before using it.")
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
        if self._in_batch:
            secs = sum(d.seconds for d in rep.disks)
            detail = (f"VM {rep.vmid}, {human(sum(d.size for d in rep.disks))} in {int(secs // 60)} min, boot test: {rep.boot}"
                      if rep.result in ("success", "boot failed") else (rep.error or rep.result))
            self._batch_step(rep.vm, rep.result, str(detail)[:200])
            return
        self.finished.emit()
        self._update_nav()

    # ============================ navigation ============================
    def _goto(self, idx):
        self.stack.setCurrentIndex(idx)
        self.steps.set(idx)
        if idx < 2:
            self._ticket("checks")
            self.checks_passed = False
        if idx == 1 and self.spec:
            self.new_name.setEnabled(not self._is_batch())
            self.new_name.setToolTip("In a batch every VM keeps its own name." if self._is_batch() else "")
            if not self.new_name.text() or getattr(self, "_name_for", None) != self.spec.name:
                self.new_name.setText(self.spec.name)
                self._name_for = self.spec.name
            if self.storage_combo.count() == 0:
                self._load_dest()
            else:
                self._apply_dest_type(self._dest_type)
        if idx == 2:
            vm = self.spec
            head = (f"<b>{len(self.batch)} VMs</b> &nbsp;·&nbsp; {sum(len(v.disks) for v in self.batch)} disk(s), "
                    f"{human(sum(v.total_provisioned for v in self.batch))} in total · migrated one after another<br>"
                    if self._is_batch() else
                    f"<b>{esc(vm.name)}</b> &nbsp;·&nbsp; {vm.cpus} vCPU · {human(vm.memory_mb * 1024**2)} RAM · {len(vm.disks)} disk(s), "
                    f"{human(vm.total_provisioned)} · {vm.firmware.value.upper()}<br>")
            self.summary.setText(
                head +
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
            self.next.setText(f"Next ({len(self.batch)} VMs)" if self._is_batch() else "Next")
            self.next.setEnabled(self.spec is not None)
        elif i == 1:
            self.next.setText("Run checks")
            self.next.setEnabled(self.storage_combo.count() > 0 and self._route_ok() and bool(self.bridge_combo.currentText().strip()))
        elif i == 2:
            n = len(self.batch_ok)
            later = self.later.isChecked()
            self.next.setText((f"Schedule {n} VMs" if later else f"Migrate {n} VMs") if self._is_batch()
                              else ("Schedule migration" if later else "Start migration"))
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
            self.batch, self.batch_ok = [], []
            self.batch_table.hide()
            self.batch_head.hide()
            self.later.setChecked(False)
            self.vm_table.clearSelection()
            self._load_vms()
            self._goto(0)
