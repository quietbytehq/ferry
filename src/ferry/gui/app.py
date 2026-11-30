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
from .migrate_page import MigratePage
from .style import QSS, force_light

ICON_PATH = Path(__file__).with_name("ferry.svg")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Ferry")
        self.setWindowIcon(QIcon(str(ICON_PATH)))
        self.resize(1180, 760)
        self.setMinimumSize(980, 640)

        self.connections = ConnectionsPage()
        self.migrate = MigratePage()
        self.history = HistoryPage()
        self.pages = QStackedWidget()
        self.pages.setObjectName("content")
        for p in (self.migrate, self.connections, self.history):
            self.pages.addWidget(p)

        self.connections.changed.connect(lambda: self.migrate.set_endpoints(self.connections.endpoints))
        self.migrate.finished.connect(self.history.reload)
        self.history.resume_requested.connect(self._resume)

        # sidebar
        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(220)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(16, 22, 16, 18)
        sl.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(QIcon(str(ICON_PATH)).pixmap(QSize(56, 56)))
        name = QLabel("Ferry")
        name.setObjectName("appname")
        tag = QLabel("VM migration")
        tag.setObjectName("tagline")
        brand = QHBoxLayout()
        brand.addWidget(logo)
        bcol = QVBoxLayout()
        bcol.setSpacing(0)
        bcol.addWidget(name)
        bcol.addWidget(tag)
        brand.addLayout(bcol, 1)
        sl.addLayout(brand)
        sl.addSpacing(22)

        self.group = QButtonGroup(self)
        for i, (label, page) in enumerate([("⇄   Migrate", self.migrate), ("⛁   Connections", self.connections), ("☰   History", self.history)]):
            b = QPushButton(label)
            b.setObjectName("navbtn")
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, p=page: self.show_page(p))
            self.group.addButton(b, i)
            sl.addWidget(b)
        sl.addStretch()
        ver = QLabel(f"Version {__version__}\nby Quiet Byte")
        ver.setObjectName("version")
        sl.addWidget(ver)

        root = QWidget()
        rl = QHBoxLayout(root)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        rl.addWidget(side)
        rl.addWidget(self.pages, 1)
        self.setCentralWidget(root)

        self.migrate.set_endpoints(self.connections.endpoints)
        # first run: start on Connections so the user can add hosts
        self.show_page(self.migrate if self.connections.endpoints else self.connections)

    def _resume(self, report):
        self.show_page(self.migrate)
        if self.migrate.resume(report):
            self.history.mark_resumed(report)
        else:
            self.show_page(self.history)

    def show_page(self, page):
        self.pages.setCurrentWidget(page)
        idx = [self.migrate, self.connections, self.history].index(page)
        self.group.button(idx).setChecked(True)
        if page is self.history:
            self.history.reload()


def main():
    import os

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
