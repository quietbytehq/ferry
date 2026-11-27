from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..preflight import FAIL, OK, WARN
from .style import AMBER, GREEN, MUTED, RED

STATUS_ICON = {OK: ("✔", GREEN), WARN: ("!", AMBER), FAIL: ("✘", RED)}


def page_header(title: str, subtitle: str, right: QWidget | None = None) -> QWidget:
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    col = QVBoxLayout()
    t = QLabel(title)
    t.setObjectName("pagetitle")
    s = QLabel(subtitle)
    s.setObjectName("pagesub")
    s.setWordWrap(True)
    col.addWidget(t)
    col.addWidget(s)
    lay.addLayout(col, 1)
    if right:
        lay.addWidget(right, 0, Qt.AlignBottom)
    return w


def card(*widgets: QWidget, title: str | None = None) -> QFrame:
    f = QFrame()
    f.setObjectName("card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(18, 16, 18, 16)
    lay.setSpacing(10)
    if title:
        t = QLabel(title)
        t.setObjectName("sectiontitle")
        lay.addWidget(t)
    for w in widgets:
        lay.addWidget(w)
    return f


class Banner(QLabel):
    def __init__(self):
        super().__init__()
        self.setWordWrap(True)
        self.setContentsMargins(12, 8, 12, 8)
        self.hide()

    def show_msg(self, kind: str, text: str):
        self.setObjectName(f"banner_{kind}")
        self.setText(text)
        self.style().unpolish(self)
        self.style().polish(self)
        self.show()


def table(headers: list[str], stretch_col: int = 0) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().hide()
    t.setShowGrid(False)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setAlternatingRowColors(False)
    t.setFocusPolicy(Qt.NoFocus)
    h = t.horizontalHeader()
    h.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    h.setSectionResizeMode(QHeaderView.ResizeToContents)
    h.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
    t.verticalHeader().setDefaultSectionSize(36)
    return t


def cell(text, color: str | None = None, data=None, bold: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text))
    if color:
        it.setForeground(_qcolor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    if data is not None:
        it.setData(Qt.UserRole, data)
    return it


def _qcolor(hex_: str):
    from PySide6.QtGui import QColor

    return QColor(hex_)


def status_cell(status: str) -> QTableWidgetItem:
    sym, col = STATUS_ICON.get(status, ("•", MUTED))
    it = cell(sym, col, bold=True)
    it.setTextAlignment(Qt.AlignCenter)
    return it


def checks_table() -> QTableWidget:
    t = table(["", "Check", "Details"], stretch_col=2)
    return t


def fill_checks(t: QTableWidget, checks) -> None:
    t.setRowCount(0)
    for c in checks:
        r = t.rowCount()
        t.insertRow(r)
        t.setItem(r, 0, status_cell(c.status))
        t.setItem(r, 1, cell(c.name))
        t.setItem(r, 2, cell(c.detail))
