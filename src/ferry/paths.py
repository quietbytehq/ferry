"""Where Ferry keeps its files, per operating system, plus small process helpers."""

from __future__ import annotations

import os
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


def reports_dir() -> Path:
    return data_dir() / "reports"


def known_hosts() -> Path:
    return config_dir() / "known_hosts"


def ferry_key() -> Path:
    """Ferry's own SSH key, created by 'Set up SSH key' in the app."""
    return config_dir() / "id_ed25519"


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
