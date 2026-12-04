from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QGraphicsDropShadowEffect, QHBoxLayout, QHeaderView, QLabel, QPushButton, QSizePolicy,
    QStyle, QStyledItemDelegate, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..preflight import FAIL, OK, WARN
from .icons import icon, icon_path, pixmap
from .style import AMBER, BORDER_STRONG, FAINT, GREEN, MUTED, NAVY, RED, TEAL, TEAL_DARK, TEXT, TONES

STATUS_ICON = {OK: ("ok", GREEN), WARN: ("warn", AMBER), FAIL: ("fail", RED)}
BADGE_ROLE = Qt.UserRole + 7     # (tone) -> drawn as a rounded pill


# ------------------------------------------------------------------ page furniture
def page_header(title: str, subtitle: str, right: QWidget | None = None) -> QWidget:
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    col = QVBoxLayout()
    col.setSpacing(3)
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


def shadow(w: QWidget, blur: int = 28, dy: int = 4, alpha: int = 22) -> QWidget:
    eff = QGraphicsDropShadowEffect(w)
    eff.setBlurRadius(blur)
    eff.setOffset(0, dy)
    eff.setColor(QColor(11, 46, 74, alpha))
    w.setGraphicsEffect(eff)
    return w


def card(*widgets: QWidget, title: str | None = None, icon_name: str | None = None) -> QFrame:
    f = QFrame()
    f.setObjectName("card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(20, 18, 20, 18)
    lay.setSpacing(12)
    if title:
        head = QHBoxLayout()
        head.setSpacing(8)
        if icon_name:
            ic = QLabel()
            ic.setPixmap(pixmap(icon_name, TEAL, 18))
            head.addWidget(ic)
        t = QLabel(title)
        t.setObjectName("sectiontitle")
        head.addWidget(t)
        head.addStretch()
        lay.addLayout(head)
    for w in widgets:
        lay.addWidget(w)
    return shadow(f)


def plain_tip(text: str) -> str:
    """A tooltip that shows text from a remote host literally (Qt would render HTML found in it) and wraps."""
    from html import escape

    return f"<qt>{escape(str(text))}</qt>"


def subhead(text: str) -> QLabel:
    lbl = QLabel(text.upper())
    lbl.setObjectName("subhead")
    return lbl


def set_icon(btn: QPushButton, name: str, size: int = 16) -> QPushButton:
    """Give a button a line icon tinted to match its style (white on primary, red on danger)."""
    kind = btn.objectName()
    col = {"primary": "#FFFFFF", "danger": RED, "ghost": TEAL_DARK}.get(kind, NAVY)
    btn.setIcon(icon(name, col, size, disabled_color="#FFFFFF" if kind == "primary" else "#AAB5C0"))
    btn.setIconSize(QSize(size, size))
    return btn


def button(text: str, icon_name: str | None = None, kind: str | None = None) -> QPushButton:
    b = QPushButton(text)
    if kind:
        b.setObjectName(kind)
    b.setCursor(Qt.PointingHandCursor)
    if icon_name:
        set_icon(b, icon_name)
    return b


class EmptyState(QWidget):
    """A friendly placeholder: icon in a soft circle, a title, a line of help and an optional action."""

    def __init__(self, icon_name: str, title: str, text: str, action: QPushButton | None = None):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setAlignment(Qt.AlignCenter)
        lay.setSpacing(10)
        circle = QLabel()
        circle.setFixedSize(72, 72)
        circle.setAlignment(Qt.AlignCenter)
        circle.setStyleSheet("background: #E4F4F4; border-radius: 36px;")
        circle.setPixmap(pixmap(icon_name, TEAL, 34, 1.8))
        t = QLabel(title)
        t.setObjectName("emptytitle")
        t.setAlignment(Qt.AlignCenter)
        s = QLabel(text)
        s.setObjectName("muted")
        s.setAlignment(Qt.AlignCenter)
        s.setWordWrap(True)
        s.setFixedWidth(440)
        lay.addWidget(circle, 0, Qt.AlignCenter)
        lay.addSpacing(4)
        lay.addWidget(t)
        lay.addWidget(s, 0, Qt.AlignCenter)
        if action:
            lay.addSpacing(6)
            lay.addWidget(action, 0, Qt.AlignCenter)


class Banner(QLabel):
    ICONS = {"ok": ("ok", "#157A52"), "warn": ("warn", "#9A6200"), "fail": ("fail", "#B53333"), "info": ("info", "#2F7FD8")}

    def __init__(self):
        super().__init__()
        self.setWordWrap(True)
        self.setTextFormat(Qt.RichText)
        self.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.setContentsMargins(12, 9, 12, 9)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.hide()

    def show_msg(self, kind: str, text: str):
        from html import escape

        self.setObjectName(f"banner_{kind}")
        name, col = self.ICONS.get(kind, self.ICONS["info"])
        img = icon_path(name, col, 2.2)
        self.setText(f'<table cellspacing="0" cellpadding="0"><tr><td valign="top" style="padding-right:9px">'
                     f'<img src="{img}" width="18" height="18"></td><td valign="middle">'
                     f'{escape(text).replace(chr(10), "<br>")}</td></tr></table>')
        self.style().unpolish(self)
        self.style().polish(self)
        self.show()


# ------------------------------------------------------------------ steps
class Stepper(QWidget):
    """Numbered circles joined by a line; finished steps get a tick."""

    def __init__(self, steps: list[str]):
        super().__init__()
        self.steps, self.idx = steps, 0
        self.setFixedHeight(46)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set(self, idx: int):
        self.idx = idx
        self.update()

    def sizeHint(self):
        return QSize(640, 46)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        f = QFont(self.font())
        f.setPointSizeF(10)
        bold = QFont(f)
        bold.setBold(True)
        fm, fmb = QFontMetrics(f), QFontMetrics(bold)
        r, gap, line = 13, 10, 44
        x, cy = 2, self.height() / 2
        for i, s in enumerate(self.steps):
            done, active = i < self.idx, i == self.idx
            c = QRectF(x, cy - r, 2 * r, 2 * r)
            if done or active:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(TEAL))
                p.drawEllipse(c)
            else:
                p.setPen(QPen(QColor(BORDER_STRONG), 1.6))
                p.setBrush(QColor("#FFFFFF"))
                p.drawEllipse(c.adjusted(0.8, 0.8, -0.8, -0.8))
            if active:
                p.setPen(QPen(QColor(30, 154, 160, 60), 4))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(c.adjusted(-3, -3, 3, 3))
            if done:
                p.drawPixmap(int(c.x() + 5), int(c.y() + 5), pixmap("check", "#FFFFFF", 16, 2.6))
            else:
                p.setFont(bold)
                p.setPen(QColor("#FFFFFF") if active else QColor(MUTED))
                p.drawText(c, Qt.AlignCenter, str(i + 1))
            x += 2 * r + gap
            p.setFont(bold if active else f)
            p.setPen(QColor(NAVY if active else (TEAL_DARK if done else MUTED)))
            w = (fmb if active else fm).horizontalAdvance(s)
            p.drawText(QRectF(x, 0, w + 4, self.height()), Qt.AlignVCenter | Qt.AlignLeft, s)
            x += w + gap + 4
            if i < len(self.steps) - 1:
                p.setPen(QPen(QColor(TEAL if done else BORDER_STRONG), 2, Qt.SolidLine, Qt.RoundCap))
                p.drawLine(int(x), int(cy), int(x + line), int(cy))
                x += line + gap
        p.end()


# ------------------------------------------------------------------ tables
class FerryDelegate(QStyledItemDelegate):
    """Keeps an item's own text colour when its row is selected, and draws badge cells as pills."""

    def initStyleOption(self, opt, index):
        super().initStyleOption(opt, index)
        fg = index.data(Qt.ForegroundRole)
        col = fg.color() if fg is not None and hasattr(fg, "color") else QColor(TEXT)
        opt.palette.setColor(QPalette.HighlightedText, col)

    def paint(self, painter, opt, index):
        tone = index.data(BADGE_ROLE)
        if not tone:
            return super().paint(painter, opt, index)
        o = type(opt)(opt)
        self.initStyleOption(o, index)
        text = o.text
        o.text = ""
        style = o.widget.style() if o.widget else None
        if style:
            style.drawControl(QStyle.CE_ItemViewItem, o, painter, o.widget)
        fgc, bgc = TONES.get(tone, TONES["muted"])
        f = QFont(o.font)
        f.setPointSizeF(max(8.0, f.pointSizeF() - 1))
        f.setBold(True)
        fm = QFontMetrics(f)
        w, h = fm.horizontalAdvance(text) + 30, fm.height() + 8
        rect = QRectF(o.rect.x() + 8, o.rect.center().y() - h / 2 + 0.5, w, h)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(rect, h / 2, h / 2)
        painter.fillPath(path, QColor(bgc))
        painter.setBrush(QColor(fgc))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QRectF(rect.x() + 10, rect.center().y() - 2.5, 5, 5))
        painter.setPen(QColor(fgc))
        painter.setFont(f)
        painter.drawText(rect.adjusted(20, 0, 0, 0), Qt.AlignVCenter | Qt.AlignLeft, text)
        painter.restore()

    def sizeHint(self, opt, index):
        s = super().sizeHint(opt, index)
        if index.data(BADGE_ROLE):
            s.setWidth(s.width() + 44)
        return s


def table(headers: list[str], stretch_col: int = 0) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels([h.upper() for h in headers])
    t.verticalHeader().hide()
    t.setShowGrid(False)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setSelectionMode(QAbstractItemView.SingleSelection)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setAlternatingRowColors(False)
    t.setFocusPolicy(Qt.NoFocus)
    t.setMouseTracking(True)
    t.setWordWrap(False)
    t.setIconSize(QSize(18, 18))
    t.setItemDelegate(FerryDelegate(t))
    t.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    h = t.horizontalHeader()
    h.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    h.setHighlightSections(False)
    h.setSectionResizeMode(QHeaderView.ResizeToContents)
    h.setSectionResizeMode(stretch_col, QHeaderView.Stretch)
    t.verticalHeader().setDefaultSectionSize(40)
    return t


def cell(text, color: str | None = None, data=None, bold: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text))
    if color:
        it.setForeground(QColor(color))
    if bold:
        f = it.font()
        f.setBold(True)
        it.setFont(f)
    if data is not None:
        it.setData(Qt.UserRole, data)
    return it


def badge(text, tone: str, data=None) -> QTableWidgetItem:
    """A table cell drawn as a coloured pill. tone: ok, warn, fail, info, teal, muted."""
    it = cell(text, data=data)
    it.setData(BADGE_ROLE, tone)
    return it


def icon_cell(text, icon_name: str, color: str, data=None, bold: bool = False) -> QTableWidgetItem:
    it = cell(text, data=data, bold=bold)
    it.setIcon(icon(icon_name, color, 18))
    return it


def _qcolor(hex_: str):
    return QColor(hex_)


def status_cell(status: str) -> QTableWidgetItem:
    name, col = STATUS_ICON.get(status, ("dot", FAINT))
    it = QTableWidgetItem("")
    it.setIcon(icon(name, col, 18))
    it.setTextAlignment(Qt.AlignCenter)
    return it


def checks_table() -> QTableWidget:
    t = table(["", "Check", "Details"], stretch_col=2)
    t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
    t.setColumnWidth(0, 44)
    return t


def fill_checks(t: QTableWidget, checks) -> None:
    t.setRowCount(0)
    for c in checks:
        r = t.rowCount()
        t.insertRow(r)
        t.setItem(r, 0, status_cell(c.status))
        t.setItem(r, 1, cell(c.name, bold=c.status == FAIL))
        t.setItem(r, 2, cell(c.detail, RED if c.status == FAIL else None))
        t.item(r, 2).setToolTip(plain_tip(c.detail))
