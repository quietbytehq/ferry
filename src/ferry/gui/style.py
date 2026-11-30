NAVY = "#0B2E4A"
NAVY_2 = "#123D5E"
TEAL = "#1E9AA0"
TEAL_DARK = "#167C81"
BG = "#F4F6F9"
CARD = "#FFFFFF"
BORDER = "#E2E7EE"
TEXT = "#1B2733"
MUTED = "#6B7A89"
GREEN = "#1E9E6A"
AMBER = "#D98A00"
RED = "#D64545"

QSS = f"""
* {{ font-size: 10.5pt; color: {TEXT}; }}
QMainWindow, QDialog, QMessageBox, #content {{ background: {BG}; }}
QLabel, QCheckBox, QRadioButton, QGroupBox {{ color: {TEXT}; background: transparent; }}
QToolTip {{ background: white; color: {TEXT}; border: 1px solid {BORDER}; }}
QMenu {{ background: white; color: {TEXT}; border: 1px solid {BORDER}; }}
QMenu::item:selected {{ background: {TEAL}; color: white; }}

#sidebar {{ background: {NAVY}; }}
#sidebar QLabel {{ color: white; }}
#appname {{ font-size: 17pt; font-weight: 700; color: white; }}
#tagline {{ color: #9FC3D6; font-size: 9pt; }}
#navbtn {{
    color: #CFE3EE; background: transparent; border: none; text-align: left;
    padding: 10px 16px; border-radius: 8px; font-size: 11pt;
}}
#navbtn:hover {{ background: {NAVY_2}; color: white; }}
#navbtn:checked {{ background: {TEAL}; color: white; font-weight: 600; }}
#version {{ color: #7FA6BC; font-size: 9pt; }}

#pagetitle {{ font-size: 18pt; font-weight: 700; }}
#pagesub {{ color: {MUTED}; }}
#card {{ background: {CARD}; border: 1px solid {BORDER}; border-radius: 12px; }}
#sectiontitle {{ font-size: 11.5pt; font-weight: 600; }}
#muted {{ color: {MUTED}; }}

QPushButton {{
    background: white; border: 1px solid {BORDER}; border-radius: 8px; padding: 7px 14px;
}}
QPushButton:hover {{ border-color: {TEAL}; }}
QPushButton:disabled {{ color: #A9B4BF; background: #F0F2F5; }}
QPushButton#primary {{ background: {TEAL}; color: white; border: none; font-weight: 600; }}
QPushButton#primary:hover {{ background: {TEAL_DARK}; }}
QPushButton#primary:disabled {{ background: #9CCFD2; color: white; }}
QPushButton#danger {{ color: {RED}; }}
QPushButton#danger:disabled {{ color: #E3A9A9; }}

QLineEdit, QComboBox, QSpinBox, QPlainTextEdit {{
    background: white; border: 1px solid {BORDER}; border-radius: 7px; padding: 6px 8px;
    selection-background-color: {TEAL};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{ border-color: {TEAL}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QSpinBox {{ padding-right: 22px; }}
QComboBox QAbstractItemView {{ background: white; color: {TEXT}; border: 1px solid {BORDER}; selection-background-color: {TEAL}; selection-color: white; outline: 0; }}

QTableWidget {{
    background: white; border: 1px solid {BORDER}; border-radius: 10px; gridline-color: transparent;
    selection-background-color: #DDF1F2; selection-color: {TEXT};
}}
QTableWidget::item {{ padding: 6px; border-bottom: 1px solid #F0F3F6; }}
QHeaderView::section {{
    background: white; color: {MUTED}; border: none; border-bottom: 1px solid {BORDER};
    padding: 8px 6px; font-weight: 600;
}}

QProgressBar {{
    background: #E8EDF2; border: none; border-radius: 7px; height: 14px; text-align: center; color: transparent;
}}
QProgressBar::chunk {{ background: {TEAL}; border-radius: 7px; }}

QCheckBox {{ spacing: 8px; }}
#stepdot {{ color: {MUTED}; padding: 4px 10px; border-radius: 12px; }}
#stepdot[active="true"] {{ background: {TEAL}; color: white; font-weight: 600; }}
#stepdot[done="true"] {{ color: {TEAL}; font-weight: 600; }}

#banner_ok {{ background: #E6F6EE; border: 1px solid #BFE6D2; border-radius: 10px; color: {GREEN}; padding: 10px 14px; font-weight: 600; }}
#banner_warn {{ background: #FFF5E0; border: 1px solid #F2DDAA; border-radius: 10px; color: {AMBER}; padding: 10px 14px; font-weight: 600; }}
#banner_fail {{ background: #FCEBEB; border: 1px solid #F1C6C6; border-radius: 10px; color: {RED}; padding: 10px 14px; font-weight: 600; }}
#banner_info {{ background: #E8F4F8; border: 1px solid #C7E3EC; border-radius: 10px; color: {NAVY}; padding: 10px 14px; }}
"""


def light_palette():
    """Ferry is designed light-only. Qt 6.5+ follows the desktop's dark mode, which would
    leave our navy text on dark dialogs, so pin a light palette and colour scheme."""
    from PySide6.QtGui import QColor, QPalette

    pal = QPalette()
    for role, col in (
        (QPalette.Window, BG), (QPalette.WindowText, TEXT), (QPalette.Base, "#FFFFFF"),
        (QPalette.AlternateBase, "#F7F9FB"), (QPalette.Text, TEXT), (QPalette.Button, "#FFFFFF"),
        (QPalette.ButtonText, TEXT), (QPalette.ToolTipBase, "#FFFFFF"), (QPalette.ToolTipText, TEXT),
        (QPalette.PlaceholderText, "#97A3AF"), (QPalette.Highlight, TEAL),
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
