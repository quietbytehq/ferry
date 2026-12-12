"""Ferry's line icons (24x24, 2px round strokes), tinted on demand.

`icon()` gives a QIcon for buttons and tables, `icon_path()` an SVG file for the stylesheet
(combo arrows, checkboxes) and rich-text labels.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

_P = {
    # navigation
    "migrate": '<path d="M4 8h13"/><path d="M13 4l4 4-4 4"/><path d="M20 16H7"/><path d="M11 12l-4 4 4 4"/>',
    "server": '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/>'
              '<path d="M7 7.5h.01M7 16.5h.01"/><path d="M11 7.5h6M11 16.5h6"/>',
    "history": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "home": '<path d="M4 11l8-7 8 7"/><path d="M6 10v10h12V10"/><path d="M10 20v-6h4v6"/>',
    # actions
    "refresh": '<path d="M20 11a8 8 0 0 0-14.6-4.5L4 8"/><path d="M4 3v5h5"/><path d="M4 13a8 8 0 0 0 14.6 4.5L20 16"/>'
               '<path d="M20 21v-5h-5"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "edit": '<path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16z"/><path d="M13.5 6.5l4 4"/>',
    "trash": '<path d="M4 7h16"/><path d="M10 11v6M14 11v6"/><path d="M6 7l1 13h10l1-13"/><path d="M9 7V4h6v3"/>',
    "plug": '<path d="M9 3v5M15 3v5"/><path d="M6 8h12v3a6 6 0 0 1-12 0z"/><path d="M12 17v4"/>',
    "play": '<path d="M7 4.5v15l12-7.5z"/>',
    "stop": '<rect x="6" y="6" width="12" height="12" rx="2"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "resume": '<path d="M4 12a8 8 0 1 0 2.3-5.6"/><path d="M4 4v4h4"/><path d="M10.5 9v6l4.5-3z"/>',
    "zap": '<path d="M13 3L5 13h6l-1 8 8-10h-6z"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="M11 12l9-9"/><path d="M16 7l3 3"/><path d="M14 9l2 2"/>',
    "arrow-right": '<path d="M5 12h14"/><path d="M13 6l6 6-6 6"/>',
    "arrow-left": '<path d="M19 12H5"/><path d="M11 6l-6 6 6 6"/>',
    "shield": '<path d="M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6z"/><path d="M8.5 12l2.5 2.5 4.5-5"/>',
    # status
    "ok": '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.7 2.7L16 9.8"/>',
    "warn": '<path d="M12 3.5L2.8 19.5h18.4z"/><path d="M12 10v4.5M12 17.2h.01"/>',
    "fail": '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v5.5M12 7.8h.01"/>',
    "dot": '<circle cx="12" cy="12" r="4" fill="{c}" stroke="none"/>',
    # stylesheet pieces
    "chevron-down": '<path d="M7 10l5 5 5-5"/>',
    "chevron-up": '<path d="M7 14l5-5 5 5"/>',
    "check": '<path d="M6 12.5l4 4L18 8.5"/>',
}

# filled boxes for checkboxes and radio-less toggles (viewBox 18x18)
_BOX = {
    "box-off": '<rect x="1" y="1" width="16" height="16" rx="4.5" fill="#FFFFFF" stroke="{c}" stroke-width="1.4"/>',
    "box-on": '<rect x="0.5" y="0.5" width="17" height="17" rx="5" fill="{c}"/>'
              '<path d="M4.8 9.3l2.8 2.8L13.2 6.4" fill="none" stroke="#FFFFFF" stroke-width="2.1" '
              'stroke-linecap="round" stroke-linejoin="round"/>',
    "box-off-disabled": '<rect x="1" y="1" width="16" height="16" rx="4.5" fill="#F1F4F7" stroke="#D5DCE4" stroke-width="1.4"/>',
    "box-on-disabled": '<rect x="0.5" y="0.5" width="17" height="17" rx="5" fill="#B9D9DB"/>'
                       '<path d="M4.8 9.3l2.8 2.8L13.2 6.4" fill="none" stroke="#FFFFFF" stroke-width="2.1" '
                       'stroke-linecap="round" stroke-linejoin="round"/>',
}


def svg(name: str, color: str, stroke: float = 2.0) -> str:
    if name in _BOX:
        body = _BOX[name].replace("{c}", color)
        return f'<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 18 18">{body}</svg>'
    body = _P[name].replace("{c}", color)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" '
            f'stroke="{color}" stroke-width="{stroke}" stroke-linecap="round" stroke-linejoin="round">{body}</svg>')


def _cache_dir() -> Path:
    # in the user's own data folder, never a shared temp folder (where another local user could plant
    # files or links under a guessable name)
    from ..paths import data_dir

    base = data_dir() / "icons"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


@lru_cache(maxsize=None)
def icon_path(name: str, color: str, stroke: float = 2.0) -> str:
    """An SVG file for the stylesheet / rich text; forward slashes so Qt's url() accepts it on Windows too."""
    data = svg(name, color, stroke)
    p = _cache_dir() / f"{name}-{hashlib.sha1(data.encode(), usedforsecurity=False).hexdigest()[:10]}.svg"
    if not p.exists() or p.read_text() != data:
        p.write_text(data)
    return p.as_posix()


@lru_cache(maxsize=None)
def pixmap(name: str, color: str, size: int = 18, stroke: float = 2.0):
    from PySide6.QtCore import QByteArray, Qt
    from PySide6.QtGui import QGuiApplication, QPainter, QPixmap
    from PySide6.QtSvg import QSvgRenderer

    dpr = max(2.0, QGuiApplication.primaryScreen().devicePixelRatio() if QGuiApplication.primaryScreen() else 2.0)
    pm = QPixmap(int(size * dpr), int(size * dpr))
    pm.fill(Qt.transparent)
    r = QSvgRenderer(QByteArray(svg(name, color, stroke).encode()))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    r.render(p)
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


def icon(name: str, color: str, size: int = 18, checked_color: str | None = None, disabled_color: str = "#AAB5C0"):
    from PySide6.QtGui import QIcon

    ic = QIcon()
    ic.addPixmap(pixmap(name, color, size), QIcon.Normal, QIcon.Off)
    ic.addPixmap(pixmap(name, checked_color or color, size), QIcon.Normal, QIcon.On)
    ic.addPixmap(pixmap(name, checked_color or color, size), QIcon.Active, QIcon.On)
    ic.addPixmap(pixmap(name, disabled_color, size), QIcon.Disabled, QIcon.Off)
    ic.addPixmap(pixmap(name, disabled_color, size), QIcon.Disabled, QIcon.On)
    return ic
