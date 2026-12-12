"""Ferry main window."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QButtonGroup, QHBoxLayout, QLabel, QMainWindow, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from .. import __version__
from .connections import ConnectionsPage
from .history import HistoryPage
from .home import HomePage
from .optimize import OptimizePage
from .migrate_page import MigratePage
from .icons import icon
from .style import QSS, force_light

ICON_PATH = Path(__file__).with_name("ferry.svg")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ferry")
        self.setWindowIcon(QIcon(str(ICON_PATH)))
        self.resize(1180, 760)
        self.setMinimumSize(980, 640)

        self.home = HomePage()
        self.connections = ConnectionsPage()
        self.migrate = MigratePage()
        self.history = HistoryPage()
        self.optimize = OptimizePage()
        self.pages = QStackedWidget()
        self.pages.setObjectName("content")
        self.order = [self.home, self.migrate, self.connections, self.history, self.optimize]
        for p in self.order:
            self.pages.addWidget(p)

        self.connections.changed.connect(lambda: self.migrate.set_endpoints(self.connections.endpoints))
        self.connections.changed.connect(lambda: self.optimize.set_endpoints(self.connections.endpoints))
        self.connections.changed.connect(lambda: self.home.set_endpoints(self.connections.endpoints))
        self.optimize.audited.connect(lambda: self.home.set_audit(self.optimize.summary))
        self.home.go.connect(lambda name: self.show_page(getattr(self, name)))
        self.migrate.finished.connect(self.history.reload)
        self.migrate.finished.connect(self.home.refresh)
        self.history.resume_requested.connect(self._resume)

        # sidebar
        side = QWidget()
        side.setObjectName("sidebar")
        side.setAttribute(Qt.WA_StyledBackground, True)
        side.setFixedWidth(228)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 22, 14, 16)
        sl.setSpacing(4)
        logo = QLabel()
        logo.setPixmap(QIcon(str(ICON_PATH)).pixmap(QSize(46, 46)))
        name = QLabel("Ferry")
        name.setObjectName("appname")
        tag = QLabel("VM migration")
        tag.setObjectName("tagline")
        pre = "".join(c for c in __version__ if c.isalpha())      # "a" in 1.0.0a1, "b" in a beta, "" in a release
        stage = {"a": "ALPHA", "b": "BETA", "rc": "PREVIEW"}.get(pre, "")
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(10)
        brand.addWidget(logo)
        bcol = QVBoxLayout()
        bcol.setSpacing(0)
        nrow = QHBoxLayout()
        nrow.setSpacing(8)
        nrow.addWidget(name)
        if stage:
            pill = QLabel(stage)
            pill.setObjectName("stagepill")
            pill.setToolTip("An early version for testing: try it on a clone first and keep a backup")
            nrow.addWidget(pill, 0, Qt.AlignVCenter)
        nrow.addStretch()
        bcol.addLayout(nrow)
        bcol.addWidget(tag)
        brand.addLayout(bcol, 1)
        brand.setAlignment(Qt.AlignTop)
        sl.addLayout(brand)
        sl.addSpacing(26)
        cap = QLabel("WORKSPACE")
        cap.setObjectName("navcaption")
        sl.addWidget(cap)
        sl.addSpacing(4)

        self.group = QButtonGroup(self)
        for i, (label, ic, page) in enumerate([("Home", "home", self.home),
                                               ("Migrate", "migrate", self.migrate),
                                               ("Connections", "server", self.connections),
                                               ("History", "history", self.history),
                                               ("Optimize", "zap", self.optimize)]):
            b = QPushButton(label)
            b.setObjectName("navbtn")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setIcon(icon(ic, "#8DB4C9", 19, checked_color="#FFFFFF"))
            b.setIconSize(QSize(19, 19))
            b.clicked.connect(lambda _=False, p=page: self.show_page(p))
            self.group.addButton(b, i)
            sl.addWidget(b)
        sl.addStretch()

        foot = QWidget()
        foot.setObjectName("sidefoot")
        foot.setAttribute(Qt.WA_StyledBackground, True)
        fl = QVBoxLayout(foot)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(2)
        self.foot_conn = QLabel()
        self.foot_conn.setObjectName("footstrong")
        self.foot_hist = QLabel()
        fl.addWidget(self.foot_conn)
        fl.addWidget(self.foot_hist)
        sl.addWidget(foot)
        sl.addSpacing(8)
        ver = QLabel(f"Version {__version__}  ·  Quiet Byte")
        ver.setObjectName("version")
        ver.setContentsMargins(6, 0, 0, 0)
        sl.addWidget(ver)
        self.connections.changed.connect(self._update_foot)
        self.migrate.finished.connect(self._update_foot)

        root = QWidget()
        rl = QHBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        rl.addWidget(side)
        rl.addWidget(self.pages, 1)
        self.setCentralWidget(root)

        self.migrate.set_endpoints(self.connections.endpoints)
        self.optimize.set_endpoints(self.connections.endpoints)
        self.home.set_endpoints(self.connections.endpoints)
        self._update_foot()
        self.show_page(self.home)              # on a first run it says where to begin

    def _update_foot(self):
        n = len(self.connections.endpoints)
        self.foot_conn.setText(f"{n} connection{'s' if n != 1 else ''}")
        try:
            from ..migrate import REPORT_DIR

            runs = len(list(REPORT_DIR.glob("*.json"))) if REPORT_DIR.exists() else 0
        except Exception:  # noqa: BLE001
            runs = 0
        self.foot_hist.setText(f"{runs} migration{'s' if runs != 1 else ''} in history")

    def _resume(self, report):
        self.show_page(self.migrate)
        if self.migrate.resume(report):
            self.history.mark_resumed(report)
        else:
            self.show_page(self.history)

    def show_page(self, page):
        self.pages.setCurrentWidget(page)
        idx = self.order.index(page)
        self.group.button(idx).setChecked(True)
        if page is self.history:
            self.history.reload()


def main():
    import os

    from ..paths import tighten_dirs

    tighten_dirs()          # folders from older versions were readable by other users of this computer

    if os.environ.get("FERRY_ASKPASS") == "1" and "FERRY_SSH_PW" in os.environ:
        # launched by ssh as its password helper (Windows build): print and exit, no window
        sys.stdout.write(os.environ["FERRY_SSH_PW"] + "\n")
        sys.stdout.flush()
        return
    QApplication.setApplicationName("Ferry")
    QApplication.setDesktopFileName("ferry")
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    force_light(app)
    app.setStyleSheet(QSS)
    app.setWindowIcon(QIcon(str(ICON_PATH)))
    splash = None
    if os.environ.get("FERRY_NO_SPLASH") != "1" and os.environ.get("FERRY_SMOKE") != "1":
        from .splash import Splash

        splash = Splash()
        splash.start()
        app.processEvents()
    w = MainWindow()
    if splash:
        def reveal():
            w.show()
            w.raise_()
            w.activateWindow()

        splash.finish(reveal)
    else:
        w.show()
    if os.environ.get("FERRY_SMOKE") == "1":  # used by CI: open the window, then quit
        from PySide6.QtCore import QTimer

        def _ok():
            print(f"FERRY_SMOKE_OK {__version__} pages={w.pages.count()}", flush=True)
            app.quit()

        QTimer.singleShot(800, _ok)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
