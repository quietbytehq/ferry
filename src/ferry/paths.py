"""Where Ferry keeps its files, per operating system, plus small process helpers."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"


def config_dir() -> Path:
    if WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "Ferry"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "ferry"


def data_dir() -> Path:
    if WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        return base / "Ferry"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "ferry"


def tighten_dirs() -> None:
    """Folders made by older versions were world-readable: close them (called once at start)."""
    if WINDOWS:
        return
    for d in (config_dir(), data_dir()):
        try:
            if d.is_dir():
                d.chmod(0o700)
                for sub in d.rglob("*"):
                    sub.chmod(0o700 if sub.is_dir() else 0o600)
        except OSError:
            pass


def reports_dir() -> Path:
    return data_dir() / "reports"


def known_hosts() -> Path:
    return config_dir() / "known_hosts"


def ferry_key() -> Path:
    """Ferry's own SSH key, created by 'Set up SSH key' in the app."""
    return config_dir() / "id_ed25519"


# A saved connection keeps the key's full path. In the Snap that path holds the revision
# (~/snap/ferry-v2v/12/...), and after an update the app runs from the next revision's copy of the same
# folder: the old path then names a file the app no longer treats as its own key, so the passphrase
# from the keyring was not used ("Private key file is encrypted").
_SNAP_KEY = re.compile(r"[/\\]snap[/\\]ferry-v2v[/\\][^/\\]+[/\\]\.config[/\\]ferry[/\\]id_ed25519$")


def is_ferry_key(key: str | None) -> bool:
    if not key:
        return False
    p = os.path.abspath(os.path.expanduser(key))
    return p == os.path.abspath(str(ferry_key())) or bool(_SNAP_KEY.search(p))


def resolve_key(key: str | None) -> str | None:
    """The key file to use: Ferry's own key at its current place, or the user's key unchanged."""
    if is_ferry_key(key):
        return str(ferry_key())
    return key


def popen_kwargs() -> dict:
    """Keep child processes (ssh) quiet and detached from the GUI on every OS."""
    if WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {"start_new_session": True}


def ssh_binary() -> str:
    if WINDOWS:
        sysroot = os.environ.get("SystemRoot", r"C:\Windows")
        builtin = Path(sysroot) / "System32" / "OpenSSH" / "ssh.exe"
        if builtin.exists():
            return str(builtin)
    return "ssh"
