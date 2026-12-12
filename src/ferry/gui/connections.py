"""Connections page: add, edit, test and remove hypervisor connections."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QLayout, QMessageBox, QPushButton, QSizePolicy, QSpinBox, QVBoxLayout, QWidget,
)

from .. import config as cfg
from ..connectors import connect
from . import workers
from .style import GREEN, MUTED, RED
from .widgets import plain_tip
from .widgets import Banner, EmptyState, badge, card, cell, icon_cell, page_header, set_icon, table


def test_endpoint(ep: cfg.Endpoint) -> str:
    with connect(ep) as c:
        return getattr(c, "version", "connected")


HINT_W = 540


class ConnectionDialog(QDialog):
    def __init__(self, parent, existing: dict[str, cfg.Endpoint], ep: cfg.Endpoint | None = None):
        super().__init__(parent)
        self.setWindowTitle("Edit connection" if ep else "Add connection")
        self.setMinimumWidth(580)
        self.existing, self.original = existing, ep
        self._tested_ok = False

        self.name = QLineEdit()
        self.name.setPlaceholderText("e.g. esxi-old, pve-lab")
        self.type = QComboBox()
        for k, label in cfg.TYPE_LABELS.items():
            self.type.addItem(label, k)
        self.host = QLineEdit()
        self.host.setPlaceholderText("IP address or hostname")
        self.port = QSpinBox()
        self.port.setRange(0, 65535)
        self.port.setSpecialValueText("default")
        self.user = QLineEdit()
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        if ep:
            self.password.setPlaceholderText("leave empty to keep the saved password")
        self.verify_ssl = QCheckBox("Certificate is signed by a trusted CA")
        self.verify_ssl.setToolTip("Leave this off for self-signed certificates: Ferry then shows the fingerprint once "
                                   "and warns you if it ever changes.")
        self.auth = QComboBox()
        self.auth.addItem("Password", "password")
        self.auth.addItem("API token (recommended)", "token")
        self.auth.currentIndexChanged.connect(self._type_changed)
        self.token_id = QLineEdit()
        self.token_id.setPlaceholderText("e.g. ferry@pve!migrate")
        self.unenc_smb = QCheckBox("Allow unencrypted SMB (only for Windows Server 2008 R2 or older, on a trusted network)")
        # vmware
        self.legacy_tls = QCheckBox("Old ESXi (5.x / 6.0): allow old TLS versions")
        self.legacy_tls.setToolTip("Allows TLS 1.0 and old ciphers for this connection only. Ferry still accepts only the "
                                   "certificate you approved, but traffic recorded on the network could be decrypted "
                                   "later by someone who gets the server's key. Tick it only for hosts that need it.")
        # proxmox
        self.node = QLineEdit()
        self.node.setPlaceholderText("leave empty to use the first node")
        self.staging = QLineEdit()
        self.staging.setPlaceholderText("/var/lib/vz/ferry-staging")
        # ssh (proxmox required, vmware optional for checksums)
        self.ssh_user = QLineEdit()
        self.ssh_user.setPlaceholderText("root")
        self.ssh_key = QLineEdit()
        self.ssh_key.setPlaceholderText("empty = Ferry's own key (Set up SSH key) or your default keys")
        browse = set_icon(QPushButton("Browse…"), "folder")
        browse.clicked.connect(self._pick_key)
        self.setup_key = set_icon(QPushButton("Set up SSH key"), "key")
        self.setup_key.setToolTip("Create Ferry's own key and install it on this Proxmox host using the password above. "
                                  "On a cluster this covers every node.")
        self.setup_key.clicked.connect(self._setup_key)
        self.remove_key = set_icon(QPushButton("Remove Ferry key"), "trash")
        self.remove_key.setToolTip("Remove Ferry's key from this Proxmox host (on a cluster: from every node)")
        self.remove_key.clicked.connect(self._remove_key)
        keyrow = QWidget()
        kv = QVBoxLayout(keyrow)
        kv.setContentsMargins(0, 0, 0, 0)
        kv.setSpacing(6)
        top = QHBoxLayout()
        top.addWidget(self.ssh_key, 1)
        top.addWidget(browse)
        kv.addLayout(top)
        btns = QHBoxLayout()
        btns.addWidget(self.setup_key)
        btns.addWidget(self.remove_key)
        btns.addStretch()
        kv.addLayout(btns)
        keyrow.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)  # never squeezed into the hint below
        # hyperv
        self.transport = QComboBox()
        self.transport.addItems(["ntlm", "kerberos", "credssp"])

        self.form = QFormLayout()
        self.form.setLabelAlignment(Qt.AlignRight)
        self.form.setVerticalSpacing(10)
        self.rows = {}
        for key, label, w in [
            ("name", "Name", self.name), ("type", "Platform", self.type), ("host", "Host", self.host),
            ("port", "Port", self.port), ("auth", "Log in with", self.auth), ("user", "Username", self.user),
            ("token_id", "Token ID", self.token_id), ("password", "Password", self.password),
            ("verify_ssl", "", self.verify_ssl), ("legacy_tls", "", self.legacy_tls), ("node", "Proxmox node", self.node),
            ("staging", "Staging folder", self.staging), ("ssh_user", "SSH user", self.ssh_user),
            ("ssh_key", "SSH key", keyrow), ("transport", "Authentication", self.transport), ("unenc_smb", "", self.unenc_smb),
        ]:
            self.form.addRow(label, w)
            self.rows[key] = w
        self.hint = QLabel()
        self.hint.setObjectName("hint")
        self.hint.setWordWrap(True)
        self.hint.setMinimumWidth(HINT_W)  # keeps the dialog at least this wide (the layout's minimum size wins)
        self.banner = Banner()

        test_btn = set_icon(QPushButton("Test connection"), "plug")
        test_btn.clicked.connect(self._test)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setObjectName("primary")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        bottom = QHBoxLayout()
        bottom.addWidget(test_btn)
        bottom.addStretch()
        bottom.addWidget(buttons)

        lay = QVBoxLayout(self)
        lay.setSizeConstraint(QLayout.SetMinimumSize)  # the dialog can't shrink below its contents
        lay.setContentsMargins(22, 20, 22, 18)
        lay.addLayout(self.form)
        lay.addWidget(self.hint)
        lay.addWidget(self.banner)
        lay.addLayout(bottom)

        self.type.currentIndexChanged.connect(self._type_changed)
        if ep:
            self._load(ep)
        self._type_changed()

    def _pick_key(self):
        from pathlib import Path

        path, _ = QFileDialog.getOpenFileName(self, "Choose SSH private key", str(Path.home() / ".ssh"))
        if path:
            self.ssh_key.setText(path)

    def _setup_key(self):
        from ..sshkeys import install_key

        from PySide6.QtWidgets import QInputDialog

        host = self.host.text().strip()
        pw = ""
        if self.auth.currentData() != "token":
            pw = self.password.text()
            if not pw and self.original:
                try:
                    pw = cfg.get_secret(self.original.name) or ""
                except cfg.ConfigError:
                    pw = ""
        if not host:
            self.banner.show_msg("fail", "Enter the host first.")
            return
        if not pw:
            pw, ok = QInputDialog.getText(self, "Root password", f"Root password for {host} (used once to install the key, "
                                          "not saved):", QLineEdit.Password)
            if not ok or not pw:
                return
        user = self.ssh_user.text().strip() or "root"
        self.banner.show_msg("info", f"Installing Ferry's SSH key on {host}…")
        self.setup_key.setEnabled(False)

        def done(path):
            self.setup_key.setEnabled(True)
            self.ssh_key.setText(path)
            self.banner.show_msg("ok", "SSH key installed and tested. On a Proxmox cluster it works for every node.")

        def fail(e):
            self.setup_key.setEnabled(True)
            self.banner.show_msg("fail", f"Could not install the key: {e}")

        workers.start(install_key, host, user, pw, 22, on_done=done, on_error=fail)

    def _remove_key(self):
        from ..sshkeys import remove_key

        host = self.host.text().strip()
        if not host:
            return
        user = self.ssh_user.text().strip() or "root"
        self.banner.show_msg("info", f"Removing Ferry's key from {host}…")
        workers.start(remove_key, host, user, 22,
                      on_done=lambda _: (self.ssh_key.clear(),
                                         self.banner.show_msg("ok", "Ferry's key removed from this host (and the cluster).")),
                      on_error=lambda e: self.banner.show_msg("fail", f"Could not remove the key: {e}"))

    def _show(self, key, visible):
        w = self.rows[key]
        w.setVisible(visible)
        lbl = self.form.labelForField(w)
        if lbl:
            lbl.setVisible(visible)

    def _type_changed(self):
        t = self.type.currentData()
        self._show("port", True)
        self._show("verify_ssl", t in ("vmware", "proxmox", "hyperv"))
        self._show("legacy_tls", t == "vmware")
        self._show("node", t == "proxmox")
        self._show("staging", t == "proxmox")
        self._show("ssh_user", t in ("proxmox", "vmware"))
        self._show("ssh_key", t in ("proxmox", "vmware", "esxssh"))
        self._show("transport", t == "hyperv")
        self._show("unenc_smb", t == "hyperv")
        token = t == "proxmox" and self.auth.currentData() == "token"
        self._show("auth", t == "proxmox")
        self._show("token_id", token)
        self._show("user", not token)
        lbl = self.form.labelForField(self.password)
        if lbl:
            lbl.setText("Token secret" if token else "Password")
        self.setup_key.setVisible(t == "proxmox")
        self.remove_key.setVisible(t == "proxmox")
        if not self.original:
            self.user.setPlaceholderText({"vmware": "root or administrator@vsphere.local", "esxssh": "root",
                                          "proxmox": "root@pam", "hyperv": "HOSTNAME\\Administrator or DOMAIN\\admin"}[t])
            self.port.setSpecialValueText({"esxssh": "22"}.get(t, "default"))
        self.hint.setText({
            "vmware": "For ESXi 5.x and newer, or vCenter 5.x and newer. SSH is optional: fill it in only for extra source-side checksums.",
            "esxssh": "For old ESX 3.x / 4.x hosts (VirtualCenter 2.x era). Ferry connects to the ESX host itself over SSH, so add "
                      "each host that holds VMs. Root SSH login must be allowed on the host: in /etc/ssh/sshd_config set "
                      "PermitRootLogin yes, then run: service sshd restart.",
            "proxmox": "Ferry uses the Proxmox API plus SSH as root to the nodes to copy, import and verify disks. "
                       "Click 'Set up SSH key' once: Ferry creates its own key and installs it with the root password "
                       "(on a cluster this covers every node).",
            "hyperv": "The host needs PowerShell remoting (Enable-PSRemoting -Force) and file sharing with admin shares (C$, D$). "
                      "Use a local administrator account.",
        }[t])
        # a wrapped label doesn't report its real height to a minimum-size layout: reserve it, or the
        # rows above get squeezed into it
        self.hint.setMinimumHeight(self.hint.heightForWidth(max(self.hint.width(), HINT_W)))
        self.adjustSize()

    def _load(self, ep: cfg.Endpoint):
        self.name.setText(ep.name)
        self.type.setCurrentIndex(self.type.findData(ep.type))
        self.host.setText(ep.host)
        self.port.setValue(ep.port or 0)
        self.user.setText(ep.user)
        self.verify_ssl.setChecked(ep.verify_ssl)
        self.legacy_tls.setChecked(ep.legacy_tls)
        self.node.setText(ep.node or "")
        self.staging.setText(ep.staging_dir or "")
        self.ssh_user.setText(ep.ssh_user or "")
        self.ssh_key.setText(ep.ssh_key or "")
        self.transport.setCurrentText(ep.transport)
        self.auth.setCurrentIndex(max(0, self.auth.findData(ep.auth)))
        self.token_id.setText(ep.token_id or "")
        self.unenc_smb.setChecked(ep.allow_unencrypted_smb)

    def _build(self) -> cfg.Endpoint:
        t = self.type.currentData()
        base = self.original
        return cfg.Endpoint(
            name=self.name.text().strip(),
            type=t,
            host=self.host.text().strip(),
            user=self.user.text().strip(),
            password_env=base.password_env if base else None,
            password_cmd=base.password_cmd if base else None,
            port=self.port.value() or None,
            verify_ssl=self.verify_ssl.isChecked(),
            legacy_tls=self.legacy_tls.isChecked() if t == "vmware" else False,
            node=(self.node.text().strip() or None) if t == "proxmox" else None,
            ssh_user=(self.ssh_user.text().strip() or ("root" if t == "proxmox" else None)) if t in ("proxmox", "vmware") else None,
            ssh_key=(self.ssh_key.text().strip() or None) if t != "hyperv" else None,
            ssh_port=22,
            staging_dir=(self.staging.text().strip() or None) if t == "proxmox" else None,
            transport=self.transport.currentText(),
            auth=self.auth.currentData() if t == "proxmox" else "password",
            token_id=(self.token_id.text().strip() or None) if t == "proxmox" and self.auth.currentData() == "token" else None,
            allow_unencrypted_smb=self.unenc_smb.isChecked() if t == "hyperv" else False,
            extra=dict(base.extra) if base else {},
        )

    def _validate(self) -> str | None:
        ep = self._build()
        if not ep.name:
            return "Give the connection a name."
        if ep.name in self.existing and (not self.original or self.original.name != ep.name):
            return f"A connection named '{ep.name}' already exists."
        if ep.name.startswith("__"):
            return "Names starting with two underscores are reserved for Ferry itself."
        if not ep.host:
            return "Enter the host."
        bad = cfg.bad_endpoint(ep.host, ep.user)
        if bad:
            return bad
        if ep.auth == "token":
            if not ep.token_id or "!" not in ep.token_id:
                return "Enter the API token ID as user@realm!tokenname."
            if not ep.user:
                ep.user = ep.token_id.split("!")[0]
                self.user.setText(ep.user)
        if not ep.user:
            return "Enter the username."
        if not self.original and not self.password.text() and not (ep.type == "esxssh" and ep.ssh_key):
            return "Enter the password."
        return None

    class _TempEndpoint(cfg.Endpoint):
        _pw: str = ""

        def password(self) -> str:  # type: ignore[override]
            return self._pw

    def _test(self):
        err = self._validate()
        if err:
            self.banner.show_msg("fail", err)
            return
        ep = self._build()
        if self.password.text():
            tmp = self._TempEndpoint(**{k: getattr(ep, k) for k in ep.__dataclass_fields__})
            tmp._pw = self.password.text()
            ep = tmp
        elif self.original:
            ep.name = self.original.name  # keyring lookup by the saved name
        self.banner.show_msg("info", f"Connecting to {ep.host}…")
        workers.start(test_endpoint, ep,
                      on_done=lambda v: self.banner.show_msg("ok", f"Connected: {v}"),
                      on_error=lambda e: self.banner.show_msg("fail", f"Could not connect. {e}"))

    def _save(self):
        err = self._validate()
        if err:
            self.banner.show_msg("fail", err)
            return
        self.result_endpoint = self._build()
        self.result_password = self.password.text() or None
        self.accept()


# platform → (icon, colour) for the connections list
PLATFORM_ICON = {"vmware": ("server", "#3E8EDE"), "esxssh": ("server", "#7A8C9E"),
                 "proxmox": ("server", "#E57000"), "hyperv": ("server", "#0078D4")}


class ConnectionsPage(QWidget):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.endpoints: dict[str, cfg.Endpoint] = {}
        add = QPushButton("Add connection")
        add.setObjectName("primary")
        set_icon(add, "plus")
        add.setCursor(Qt.PointingHandCursor)
        add.clicked.connect(self.add)

        self.table = table(["Name", "Platform", "Host", "User", "Status"], stretch_col=4)
        self.table.doubleClicked.connect(lambda *_: self.edit())
        self.table.itemSelectionChanged.connect(self._sel)

        self.btn_test = set_icon(QPushButton("Test"), "plug")
        self.btn_edit = set_icon(QPushButton("Edit"), "edit")
        self.btn_del = QPushButton("Remove")
        self.btn_del.setObjectName("danger")
        set_icon(self.btn_del, "trash")
        self.btn_test_all = set_icon(QPushButton("Test all"), "plug")
        self.btn_test.clicked.connect(self.test_selected)
        self.btn_edit.clicked.connect(self.edit)
        self.btn_del.clicked.connect(self.remove)
        self.btn_test_all.clicked.connect(self.test_all)
        row = QHBoxLayout()
        for b in (self.btn_test, self.btn_edit, self.btn_del):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self.btn_test_all)

        first = QPushButton("Add your first connection")
        first.setObjectName("primary")
        set_icon(first, "plus")
        first.setCursor(Qt.PointingHandCursor)
        first.clicked.connect(self.add)
        self.empty = EmptyState("server", "No connections yet",
                                "Add your VMware or ESX hosts, your Proxmox cluster and your Hyper-V host. "
                                "Ferry keeps the passwords in your system keyring.", first)
        self.banner = Banner()

        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 28, 32, 28)
        lay.setSpacing(16)
        lay.addWidget(page_header("Connections", "The hypervisors Ferry can move VMs between. Passwords are kept in your system keyring.", add))
        lay.addWidget(self.banner)
        holder = QWidget()
        hl = QVBoxLayout(holder)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.addWidget(self.table)
        hl.addWidget(self.empty)
        hl.addLayout(row)
        lay.addWidget(card(holder), 1)
        self.reload()

    # ---- data ------------------------------------------------------------------
    def reload(self):
        try:
            self.endpoints = cfg.load()
        except cfg.ConfigError as e:
            self.banner.show_msg("fail", str(e))
            self.endpoints = {}
        self.table.setRowCount(0)
        for ep in self.endpoints.values():
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, cell(ep.name, data=ep.name, bold=True))
            ic, col = PLATFORM_ICON.get(ep.type, ("server", MUTED))
            self.table.setItem(r, 1, icon_cell(cfg.TYPE_LABELS[ep.type] + (" (legacy TLS)" if ep.legacy_tls else ""), ic, col))
            self.table.setItem(r, 2, cell(ep.host))
            self.table.setItem(r, 3, cell(ep.user))
            self.table.setItem(r, 4, badge("not tested", "muted"))
        has = bool(self.endpoints)
        self.table.setVisible(has)
        self.empty.setVisible(not has)
        for b in (self.btn_test, self.btn_edit, self.btn_del, self.btn_test_all):
            b.setVisible(has)
        self._sel()
        self.changed.emit()

    def _selected(self) -> cfg.Endpoint | None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        return self.endpoints.get(self.table.item(rows[0].row(), 0).data(Qt.UserRole))

    def _sel(self):
        on = self._selected() is not None
        for b in (self.btn_test, self.btn_edit, self.btn_del):
            b.setEnabled(on)
        self.btn_test_all.setEnabled(bool(self.endpoints))

    def _row_of(self, name):
        for r in range(self.table.rowCount()):
            if self.table.item(r, 0).data(Qt.UserRole) == name:
                return r
        return -1

    def _set_status(self, name, text, color):
        r = self._row_of(name)
        if r >= 0:
            tone = {GREEN: "ok", RED: "fail"}.get(color, "muted")
            it = badge(text, tone)
            it.setToolTip(plain_tip(text))
            self.table.setItem(r, 4, it)

    # ---- actions -----------------------------------------------------------------
    def add(self):
        self._open_dialog(None)

    def edit(self):
        ep = self._selected()
        if ep:
            self._open_dialog(ep)

    def _open_dialog(self, ep):
        dlg = ConnectionDialog(self, self.endpoints, ep)
        if dlg.exec() != QDialog.Accepted:
            return
        new = dlg.result_endpoint
        try:
            if ep and ep.name != new.name:
                old_pw = None
                try:
                    old_pw = cfg.get_secret(ep.name)
                except cfg.ConfigError:
                    pass
                self.endpoints.pop(ep.name, None)
                cfg.delete_secret(ep.name)
                if old_pw and not dlg.result_password:
                    cfg.set_secret(new.name, old_pw)
            if dlg.result_password:
                cfg.set_secret(new.name, dlg.result_password)
            self.endpoints[new.name] = new
            cfg.save(self.endpoints)
            self.banner.hide()
        except cfg.ConfigError as e:
            self.banner.show_msg("fail", str(e))
        self.reload()

    def remove(self):
        ep = self._selected()
        if not ep:
            return
        if QMessageBox.question(self, "Remove connection", f"Remove '{ep.name}' and its saved password?") != QMessageBox.Yes:
            return
        self.endpoints.pop(ep.name, None)
        cfg.delete_secret(ep.name)
        cfg.save(self.endpoints)
        self.reload()

    def test_selected(self):
        ep = self._selected()
        if ep:
            self._test(ep)

    def test_all(self):
        for ep in self.endpoints.values():
            self._test(ep)

    def _test(self, ep):
        self._set_status(ep.name, "connecting…", MUTED)
        workers.start(test_endpoint, ep,
                      on_done=lambda v, n=ep.name: self._set_status(n, f"connected · {v}", GREEN),
                      on_error=lambda e, n=ep.name: self._set_status(n, f"failed · {str(e)[:90]}", RED))
