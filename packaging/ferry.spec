# PyInstaller spec: builds dist/Ferry/ with the Ferry app and (on Windows) ferry-askpass.exe.
# Run from the repository root:  pyinstaller packaging/ferry.spec
import sys
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

WIN = sys.platform == "win32"
hidden = (
    collect_submodules("pyVmomi")
    + collect_submodules("proxmoxer")
    + collect_submodules("keyring.backends")
    + collect_submodules("winrm")
    + collect_submodules("smbclient")
    + collect_submodules("smbprotocol")
    + collect_submodules("spnego")
    + ["PySide6.QtSvg"]  # Ferry's line icons are drawn from SVG
    + ["ferry.connectors.vmware", "ferry.connectors.esxssh", "ferry.connectors.proxmox", "ferry.connectors.hyperv"]
)
datas = [("../src/ferry/gui/ferry.svg", "ferry/gui")] + collect_data_files("pyVmomi")
excludes = ["tkinter", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtQuick", "PySide6.QtQml",
            "PySide6.Qt3DCore", "PySide6.QtMultimedia", "PySide6.QtPdf"]

app = Analysis(["launch.py"], pathex=["../src"], hiddenimports=hidden, datas=datas, excludes=excludes)
app_pyz = PYZ(app.pure)
app_exe = EXE(app_pyz, app.scripts, [], exclude_binaries=True, name="Ferry", console=False,
              icon="windows/ferry.ico" if WIN else None)
parts = [app_exe, app.binaries, app.datas]

if WIN:
    ask = Analysis(["../src/ferry/askpass.py"], pathex=["../src"], excludes=excludes + ["PySide6"])
    ask_exe = EXE(PYZ(ask.pure), ask.scripts, [], exclude_binaries=True, name="ferry-askpass", console=True)
    parts += [ask_exe, ask.binaries, ask.datas]

coll = COLLECT(*parts, name="Ferry")
