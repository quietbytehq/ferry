"""Home page: where things stand and where to start. Reads only local files; it never talks to a server."""

from __future__ import annotations

import json

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from .. import __version__
from .. import config as cfg
from .icons import pixmap
from .style import TEAL
from .widgets import Banner, button, card, page_header, shadow, subhead

NEW = [
    ("Proxmox as a source", "A Proxmox VM can now move to Hyper-V. Its disks are read on the node through a read-only "
                            "export; the VM on Proxmox is not changed or deleted."),
    ("Fix several VMs", "On the Optimize page, tick VMs and let Ferry make the default changes one after another, "
                        "with a backup first and one report at the end."),
    ("Dry run", "In 'Fix this VM', run every check of a real run and see what would happen. Nothing is changed."),
    ("Run reports", "Every fix leaves a page you can open, print or send: what changed, the restore point, the "
                    "settings from before."),
    ("Linux guests", "Linux VMs on IDE, SATA or an emulated network card can move to VirtIO once Ferry has seen that "
                     "Linux can boot from it."),
    ("Hands-free driver step", "Give the Windows administrator sign-in once and Ferry attaches the CD, installs the "
                               "VirtIO tools and waits for the drivers. The password is never saved."),
    ("Pinned connections", "The certificate you approved is checked on the connection that carries your password, "
                           "not only on a first look."),
]


def latest_migration() -> dict | None:
    """The newest migration report, or None. Broken files are skipped."""
    try:
        from ..migrate import REPORT_DIR

        files = sorted(REPORT_DIR.glob("*.json"), reverse=True) if REPORT_DIR.exists() else []
    except Exception:  # noqa: BLE001
        return None
    for f in files[:5]:
        try:
            rep = json.loads(f.read_text())
            if isinstance(rep, dict) and rep.get("vm"):
                rep["_count"] = len(files)
                return rep
        except (OSError, ValueError):
            continue
    return None


def connection_summary(endpoints: dict) -> tuple[str, str]:
    """('4', '2 VMware · 1 Proxmox · 1 Hyper-V') for the home page."""
    kinds: dict[str, int] = {}
    for ep in endpoints.values():
        label = {"vmware": "VMware", "esxssh": "VMware", "proxmox": "Proxmox", "hyperv": "Hyper-V"}.get(ep.type, ep.type)
        kinds[label] = kinds.get(label, 0) + 1
    return str(len(endpoints)), " · ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "none yet"


class Stat(QFrame):
    """A number with a caption and one line below it."""

    def __init__(self, icon_name: str, caption: str):
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(2)
        head = QHBoxLayout()
        head.setSpacing(8)
        ic = QLabel()
        ic.setPixmap(pixmap(icon_name, TEAL, 18))
        head.addWidget(ic)
        head.addWidget(subhead(caption))
        head.addStretch()
        self.value = QLabel("—")
        self.value.setObjectName("bigstat")
        self.value.setTextFormat(Qt.PlainText)
        self.line = QLabel("")
        self.line.setObjectName("hint")
        self.line.setWordWrap(True)
        self.line.setTextFormat(Qt.PlainText)
        lay.addLayout(head)
        lay.addWidget(self.value)
        lay.addWidget(self.line)
        lay.addStretch()
        shadow(self)

    def set(self, value: str, line: str):
        self.value.setText(value)
        self.line.setText(line)


class Action(QFrame):
    """An icon, a title, a sentence and one button."""

    def __init__(self, icon_name: str, title: str, text: str, label: str, primary: bool = False):
        super().__init__()
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(8)
        circle = QLabel()
        circle.setFixedSize(42, 42)
        circle.setAlignment(Qt.AlignCenter)
        circle.setStyleSheet("background: #E4F4F4; border-radius: 21px;")
        circle.setPixmap(pixmap(icon_name, TEAL, 22, 1.9))
        t = QLabel(title)
        t.setObjectName("sectiontitle")
        s = QLabel(text)
        s.setObjectName("hint")
        s.setWordWrap(True)
        self.btn = button(label, "arrow-right", "primary" if primary else None)
        self.btn.setLayoutDirection(Qt.RightToLeft)
        lay.addWidget(circle)
        lay.addWidget(t)
        lay.addWidget(s, 1)
        lay.addWidget(self.btn, 0, Qt.AlignLeft)
        shadow(self)


class HomePage(QWidget):
    go = Signal(str)                       # "migrate" | "connections" | "history" | "optimize"

    def __init__(self):
        super().__init__()
        self.banner = Banner()
        self.conn = Stat("server", "Connections")
        self.hist = Stat("history", "Migrations")
        self.opt = Stat("zap", "Proxmox check")
        stats = QHBoxLayout()
        stats.setSpacing(16)
        for s in (self.conn, self.hist, self.opt):
            stats.addWidget(s, 1)

        self.a_migrate = Action("migrate", "Migrate a VM", "Copy a VM from VMware to Proxmox or Hyper-V, or from Proxmox "
                                "to Hyper-V. Ferry checks space first and verifies every byte.", "Start a migration",
                                primary=True)
        self.a_opt = Action("zap", "Check my Proxmox VMs", "A read-only look at every VM: what slows it down and what "
                            "to change. Nothing changes until you say so.", "Open Optimize")
        self.a_conn = Action("plug", "Connections", "Add or test your vCenter, ESXi, Proxmox and Hyper-V hosts.",
                             "Open Connections")
        self.a_migrate.btn.clicked.connect(lambda: self.go.emit("migrate"))
        self.a_opt.btn.clicked.connect(lambda: self.go.emit("optimize"))
        self.a_conn.btn.clicked.connect(lambda: self.go.emit("connections"))
        acts = QHBoxLayout()
        acts.setSpacing(16)
        for a in (self.a_migrate, self.a_opt, self.a_conn):
            acts.addWidget(a, 1)

        news = QWidget()
        g = QGridLayout(news)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(28)
        g.setVerticalSpacing(12)
        for i, (title, text) in enumerate(NEW):
            lbl = QLabel(f"<b>{title}</b><br><span style='color:#6B7A89'>{text}</span>")
            lbl.setTextFormat(Qt.RichText)
            lbl.setWordWrap(True)
            lbl.setAlignment(Qt.AlignTop)
            g.addWidget(lbl, i // 2, i % 2)
        g.setColumnStretch(0, 1)
        g.setColumnStretch(1, 1)
        note = QLabel("This is an alpha: test on a clone first and keep a backup you have checked.")
        note.setObjectName("hint")
        note.setWordWrap(True)
        news_card = card(news, note, title=f"New in {__version__}", icon_name="info")

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(2, 2, 2, 12)        # room for the card shadows
        lay.setSpacing(16)
        lay.addWidget(self.banner)
        lay.addLayout(stats)
        lay.addLayout(acts)
        lay.addWidget(news_card)
        lay.addStretch()
        scroll = QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)

        root = QVBoxLayout(self)
        root.setContentsMargins(34, 28, 34, 24)
        root.setSpacing(16)
        root.addWidget(page_header("Welcome to Ferry", "Move VMs from VMware to Proxmox or Hyper-V, and tune the ones "
                                                       "already on Proxmox."))
        root.addWidget(scroll, 1)
        self._endpoints: dict[str, cfg.Endpoint] = {}
        self._audit: dict | None = None
        self.refresh()

    def set_endpoints(self, endpoints: dict):
        self._endpoints = endpoints
        self.refresh()

    def set_audit(self, summary: dict | None):
        """Numbers from the Optimize page's latest check in this session."""
        self._audit = summary
        self.refresh()

    def refresh(self):
        n, kinds = connection_summary(self._endpoints)
        self.conn.set(n, kinds)
        types = {e.type for e in self._endpoints.values()}
        has_px, has_hv = "proxmox" in types, "hyperv" in types
        has_src = bool(types & {"vmware", "esxssh"}) or (has_px and has_hv)      # a Proxmox VM can go to Hyper-V
        has_dst = has_px or has_hv
        if not self._endpoints:
            self.banner.show_msg("info", "Start by adding your hypervisors on the Connections page: a VMware or Proxmox "
                                         "source and a Proxmox or Hyper-V destination.")
        elif not (has_src and has_dst):
            self.banner.show_msg("info", "To migrate, Ferry needs a source and a destination: VMware to Proxmox or "
                                         "Hyper-V, or Proxmox to Hyper-V. "
                                         + ("Add a VMware connection, or a Hyper-V host for your Proxmox VMs."
                                            if not has_src else "Add a destination."))
        else:
            self.banner.hide()
        self.a_migrate.btn.setEnabled(has_src and has_dst)
        self.a_opt.btn.setEnabled(has_px)
        last = latest_migration()
        if last:
            when = str(last.get("started", ""))[:10]
            self.hist.set(str(last.get("_count", 1)), f"Latest: {last.get('vm')}, {last.get('result', '?')}"
                          + (f", {when}" if when else ""))
        else:
            self.hist.set("0", "No migration yet")
        a = self._audit
        if a:
            self.opt.set(str(a.get("need", 0)), f"need work of {a.get('vms', 0)} VMs on {a.get('cluster', '')}; "
                                                f"{a.get('could', 0)} could be better")
        else:
            self.opt.set("—", "Not checked in this session. Open Optimize to look (read-only)." if has_px else
                         "Add a Proxmox cluster to check its VMs.")

    def showEvent(self, e):
        super().showEvent(e)
        self.refresh()
