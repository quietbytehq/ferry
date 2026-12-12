"""Ferry's look: navy + teal from the app icon, white cards on a soft grey canvas."""

from .icons import icon_path

NAVY = "#0B2E4A"
NAVY_2 = "#123D5E"
NAVY_3 = "#0E3A57"
TEAL = "#1E9AA0"
TEAL_DARK = "#167C81"
TEAL_SOFT = "#E4F4F4"
BG = "#F3F6F9"
CARD = "#FFFFFF"
BORDER = "#E3E8EF"
BORDER_STRONG = "#D3DBE4"
TEXT = "#1B2733"
MUTED = "#6B7A89"
FAINT = "#97A3AF"
GREEN = "#1E9E6A"
AMBER = "#D98A00"
RED = "#D64545"
BLUE = "#2F7FD8"

# badge colours: (text, background)
TONES = {
    "ok": (GREEN, "#E3F5EC"),
    "warn": ("#B87300", "#FFF3DC"),
    "fail": (RED, "#FCE8E8"),
    "info": (BLUE, "#E6F0FB"),
    "teal": (TEAL_DARK, TEAL_SOFT),
    "muted": (MUTED, "#EEF2F6"),
}

_down = icon_path("chevron-down", MUTED, 2.2)
_up = icon_path("chevron-up", MUTED, 2.2)
_box_off = icon_path("box-off", "#B4C0CC")
_box_off_hover = icon_path("box-off", TEAL)
_box_on = icon_path("box-on", TEAL)
_box_off_dis = icon_path("box-off-disabled", "#D5DCE4")
_box_on_dis = icon_path("box-on-disabled", "#B9D9DB")

QSS = f"""
* {{ font-size: 10.5pt; color: {TEXT}; }}
QMainWindow, QDialog, QMessageBox, #content {{ background: {BG}; }}
QLabel, QCheckBox, QRadioButton, QGroupBox {{ color: {TEXT}; background: transparent; }}
QToolTip {{ background: {NAVY}; color: white; border: none; padding: 6px 9px; border-radius: 6px; }}
QMenu {{ background: white; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 8px; padding: 4px; }}
QMenu::item {{ padding: 6px 18px; border-radius: 6px; }}
QMenu::item:selected {{ background: {TEAL_SOFT}; color: {TEXT}; }}

/* ---------- sidebar ---------- */
#sidebar {{ background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 {NAVY}, stop:1 {NAVY_3}); }}
#sidebar QLabel {{ color: white; }}
#appname {{ font-size: 17pt; font-weight: 700; color: white; }}
#tagline {{ color: #8DB4C9; font-size: 9pt; }}
#sidebar #stagepill {{ color: #0B2E4A; background: #7FD6D2; border-radius: 7px; padding: 1px 7px; font-size: 7.5pt;
                      font-weight: 800; letter-spacing: 1px; }}
#navcaption {{ color: #6F93A8; font-size: 8pt; font-weight: 700; letter-spacing: 1px; padding-left: 14px; }}
#navbtn {{
    color: #C9DDE9; background: transparent; border: none; border-left: 3px solid transparent; text-align: left;
    padding: 10px 14px; border-radius: 9px; font-size: 10.5pt; font-weight: 500;
}}
#navbtn:hover {{ background: rgba(255, 255, 255, 0.07); color: white; }}
#navbtn:checked {{ background: rgba(43, 179, 177, 0.20); color: white; font-weight: 600; border-left: 3px solid #2BB3B1; }}
#sidefoot {{ background: rgba(255, 255, 255, 0.06); border-radius: 10px; }}
#sidefoot QLabel {{ color: #A9C6D6; font-size: 9pt; }}
#sidefoot #footstrong {{ color: white; font-weight: 600; font-size: 9.5pt; }}
#version {{ color: #7FA6BC; font-size: 8.5pt; }}

/* ---------- page furniture ---------- */
#pagetitle {{ font-size: 20pt; font-weight: 700; color: {NAVY}; }}
#pagesub {{ color: {MUTED}; font-size: 10pt; }}
#card {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 14px; }}
#sectiontitle {{ font-size: 11.5pt; font-weight: 600; color: {NAVY}; }}
#subhead {{ color: {MUTED}; font-size: 8.5pt; font-weight: 700; letter-spacing: 0.8px; }}
#muted {{ color: {MUTED}; }}
#hint {{ color: {MUTED}; font-size: 9.5pt; }}
#emptytitle {{ font-size: 13pt; font-weight: 600; color: {NAVY}; }}
#bigstat {{ font-size: 22pt; font-weight: 700; color: {NAVY}; }}

/* ---------- buttons ---------- */
QPushButton {{
    background: white; border: 1px solid {BORDER_STRONG}; border-radius: 9px; padding: 7px 15px; font-weight: 500;
    min-height: 20px;
}}
QPushButton:hover {{ border-color: {TEAL}; background: #FAFDFD; }}
QPushButton:pressed {{ background: {TEAL_SOFT}; }}
QPushButton:disabled {{ color: #A9B4BF; background: #F3F5F8; border-color: {BORDER}; }}
QPushButton#primary {{
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #22A6AC, stop:1 {TEAL});
    color: white; border: 1px solid {TEAL_DARK}; font-weight: 600; padding: 7px 18px;
}}
QPushButton#primary:hover {{ background: {TEAL_DARK}; }}
QPushButton#primary:pressed {{ background: #11686C; }}
QPushButton#primary:disabled {{ background: #A9D6D8; border-color: #A9D6D8; color: white; }}
QPushButton#danger {{ color: {RED}; }}
QPushButton#danger:hover {{ border-color: {RED}; background: #FFF6F6; }}
QPushButton#danger:disabled {{ color: #E3A9A9; }}
QPushButton#ghost {{ background: transparent; border: none; color: {TEAL_DARK}; font-weight: 600; padding: 6px 8px; }}
QPushButton#ghost:hover {{ background: {TEAL_SOFT}; }}

/* ---------- inputs ---------- */
QLineEdit, QComboBox, QSpinBox, QDateTimeEdit, QPlainTextEdit {{
    background: white; border: 1px solid {BORDER_STRONG}; border-radius: 9px; padding: 6px 10px;
    selection-background-color: {TEAL}; selection-color: white; min-height: 20px;
}}
QLineEdit:hover, QComboBox:hover, QSpinBox:hover {{ border-color: #B5C2CF; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDateTimeEdit:focus, QPlainTextEdit:focus {{ border-color: {TEAL}; }}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDateTimeEdit:disabled {{ background: #F3F5F8; color: {FAINT}; }}
QLineEdit[echoMode="2"] {{ lineedit-password-character: 9679; }}
QComboBox {{ padding-right: 30px; }}
QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right; border: none; width: 28px; }}
QComboBox::down-arrow {{ image: url({_down}); width: 16px; height: 16px; }}
QComboBox QAbstractItemView {{
    background: white; color: {TEXT}; border: 1px solid {BORDER}; border-radius: 8px; padding: 4px; outline: 0;
    selection-background-color: {TEAL_SOFT}; selection-color: {TEXT};
}}
QComboBox QAbstractItemView::item {{ min-height: 28px; padding: 0 8px; border-radius: 6px; }}
QSpinBox {{ padding-right: 26px; }}
QSpinBox::up-button, QSpinBox::down-button {{
    subcontrol-origin: border; width: 22px; border: none; border-left: 1px solid {BORDER}; background: transparent;
}}
QSpinBox::up-button {{ subcontrol-position: top right; border-top-right-radius: 9px; }}
QSpinBox::down-button {{ subcontrol-position: bottom right; border-bottom-right-radius: 9px; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: {TEAL_SOFT}; }}
QSpinBox::up-arrow {{ image: url({_up}); width: 12px; height: 12px; }}
QSpinBox::down-arrow {{ image: url({_down}); width: 12px; height: 12px; }}

QCheckBox {{ spacing: 9px; }}
QCheckBox::indicator {{ width: 18px; height: 18px; }}
QCheckBox::indicator:unchecked {{ image: url({_box_off}); }}
QCheckBox::indicator:unchecked:hover {{ image: url({_box_off_hover}); }}
QCheckBox::indicator:checked {{ image: url({_box_on}); }}
QCheckBox::indicator:unchecked:disabled {{ image: url({_box_off_dis}); }}
QCheckBox::indicator:checked:disabled {{ image: url({_box_on_dis}); }}
QCheckBox:disabled {{ color: {FAINT}; }}

/* ---------- tables ---------- */
QTableWidget {{
    background: white; border: 1px solid {BORDER}; border-radius: 11px; gridline-color: transparent;
    selection-background-color: #E2F3F3; selection-color: {TEXT}; outline: 0;
}}
QTableWidget::item {{ padding: 0 8px; border-bottom: 1px solid #EEF2F6; }}
QTableWidget::item:hover {{ background: #F5FAFA; }}
QTableWidget::item:selected {{ background: #E2F3F3; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{
    background: #F8FAFC; color: {MUTED}; border: none; border-bottom: 1px solid {BORDER};
    padding: 9px 8px; font-weight: 700; font-size: 8.5pt;
}}
QHeaderView::section:first {{ border-top-left-radius: 11px; }}
QHeaderView::section:last {{ border-top-right-radius: 11px; }}
QTableCornerButton::section {{ background: transparent; border: none; }}

/* ---------- scrollbars ---------- */
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 4px 2px; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px 4px; }}
QScrollBar::handle {{ background: #CBD4DE; border-radius: 3px; min-height: 28px; min-width: 28px; }}
QScrollBar::handle:hover {{ background: #A9B6C4; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}

/* ---------- progress, log, splitter ---------- */
QProgressBar {{ background: #E7EDF2; border: none; border-radius: 6px; max-height: 12px; min-height: 12px;
               text-align: center; color: transparent; }}
QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2BB3B1, stop:1 {TEAL}); border-radius: 6px; }}
#log {{ background: #F8FAFC; border: 1px solid {BORDER}; border-radius: 10px; padding: 8px 10px;
        font-family: "Ubuntu Mono", "JetBrains Mono", "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace; font-size: 9.5pt; }}
QSplitter::handle {{ background: transparent; }}
#report {{ background: white; border: 1px solid {BORDER}; border-radius: 10px; padding: 6px 12px; }}

/* ---------- banners ---------- */
#banner_ok, #banner_warn, #banner_fail, #banner_info {{ border-radius: 10px; padding: 10px 14px; }}
#banner_ok {{ background: #E8F7EF; border: 1px solid #C3E8D4; color: #157A52; font-weight: 600; }}
#banner_warn {{ background: #FFF6E3; border: 1px solid #F3DFAE; color: #9A6200; font-weight: 600; }}
#banner_fail {{ background: #FDECEC; border: 1px solid #F3C9C9; color: #B53333; font-weight: 600; }}
#banner_info {{ background: #EAF3FB; border: 1px solid #CFE2F4; color: {NAVY}; }}

/* ---------- dialogs ---------- */
QDialogButtonBox QPushButton {{ min-width: 80px; }}
"""


def light_palette():
    """Ferry is designed light-only. Qt 6.5+ follows the desktop's dark mode, which would
    leave our navy text on dark dialogs, so pin a light palette and colour scheme."""
    from PySide6.QtGui import QColor, QPalette

    pal = QPalette()
    for role, col in (
        (QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, "#FFFFFF"),
        (QPalette.AlternateBase, "#F7F9FB"), (QPalette.Text, TEXT), (QPalette.Button, "#FFFFFF"),
        (QPalette.ButtonText, TEXT), (QPalette.ToolTipBase, NAVY), (QPalette.ToolTipText, "#FFFFFF"),
        (QPalette.PlaceholderText, FAINT), (QPalette.Highlight, TEAL),
        (QPalette.HighlightedText, "#FFFFFF"), (QPalette.Link, TEAL), (QPalette.BrightText, "#FFFFFF"),
    ):
        pal.setColor(role, QColor(col))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor("#A9B4BF"))
    return pal


def force_light(app) -> None:
    try:
        from PySide6.QtCore import Qt

        app.styleHints().setColorScheme(Qt.ColorScheme.Light)  # Qt 6.8+
    except Exception:
        pass
    app.setPalette(light_palette())
