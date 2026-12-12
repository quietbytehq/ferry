"""Saved connections.

Connections are stored in ~/.config/ferry/endpoints.toml and managed from the
app. Passwords are never written to that file: they go to the system keyring
(GNOME Keyring / KWallet on Linux, Credential Manager on Windows). For
scripted setups, password_env or password_cmd still work.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

from .paths import config_dir

DEFAULT_PATH = config_dir() / "endpoints.toml"
KEYRING_SERVICE = "ferry"
VALID_TYPES = {"vmware", "esxssh", "proxmox", "hyperv"}
TYPE_LABELS = {
    "vmware": "VMware ESXi / vCenter (API)",
    "esxssh": "VMware ESX 3.x / 4.x (SSH)",
    "proxmox": "Proxmox VE",
    "hyperv": "Microsoft Hyper-V",
}
SOURCE_TYPES = ("vmware", "esxssh", "proxmox", "hyperv")
DEST_TYPES = ("proxmox", "hyperv")


class ConfigError(Exception):
    pass


@dataclass
class Endpoint:
    name: str
    type: str
    host: str
    user: str
    password_env: str | None = None
    password_cmd: str | None = None
    port: int | None = None
    verify_ssl: bool = False
    legacy_tls: bool = False
    node: str | None = None
    ssh_user: str | None = None
    ssh_key: str | None = None
    ssh_port: int = 22
    staging_dir: str | None = None
    transport: str = "ntlm"
    auth: str = "password"            # Proxmox: "password" or "token" (API token; secret kept in the keyring)
    token_id: str | None = None       # Proxmox API token id, e.g. ferry@pve!migrate
    allow_unencrypted_smb: bool = False  # Hyper-V: only for hosts older than Windows Server 2012
    extra: dict = field(default_factory=dict)

    def password(self) -> str:
        if self.password_env:
            value = os.environ.get(self.password_env)
            if value is None:
                raise ConfigError(f"[{self.name}] environment variable {self.password_env} is not set")
            return value
        if self.password_cmd:
            out = subprocess.run(shlex.split(self.password_cmd), capture_output=True, text=True)
            if out.returncode != 0:
                raise ConfigError(f"[{self.name}] password_cmd failed: {out.stderr.strip()}")
            return out.stdout.splitlines()[0] if out.stdout else ""
        value = get_secret(self.name)
        if value is None:
            raise ConfigError(f"No password saved for '{self.name}'. Edit the connection and enter it.")
        return value


KNOWN_KEYS = {f.name for f in fields(Endpoint) if f.name not in ("name", "extra")}


# ---- keyring -----------------------------------------------------------------
def _keyring_hint() -> str:
    if os.environ.get("SNAP_NAME") == "ferry-v2v" or os.environ.get("SNAP"):
        return (" — the snap needs permission to use your keyring. Run once in a terminal: "
                "sudo snap connect ferry-v2v:password-manager-service   then restart Ferry.")
    return " — make sure a keyring service (GNOME Keyring or KWallet) is running and unlocked."


def get_secret(name: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(KEYRING_SERVICE, name)
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"System keyring not available: {e}{_keyring_hint()}") from e


def set_secret(name: str, value: str) -> None:
    try:
        import keyring

        keyring.set_password(KEYRING_SERVICE, name, value)
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"Could not save the password in the system keyring: {e}{_keyring_hint()}") from e


def delete_secret(name: str) -> None:
    try:
        import keyring

        keyring.delete_password(KEYRING_SERVICE, name)
    except Exception:  # noqa: BLE001
        pass


# ---- file --------------------------------------------------------------------
def load(path: Path | str | None = None) -> dict[str, Endpoint]:
    path = Path(path).expanduser() if path else DEFAULT_PATH
    if not path.exists():
        return {}
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    endpoints: dict[str, Endpoint] = {}
    for name, raw in (data.get("endpoints") or {}).items():
        if raw.get("type") not in VALID_TYPES:
            raise ConfigError(f"[{name}] type must be one of {sorted(VALID_TYPES)}")
        for req in ("host", "user"):
            if not raw.get(req):
                raise ConfigError(f"[{name}] missing '{req}'")
        known = {k: v for k, v in raw.items() if k in KNOWN_KEYS}
        extra = {k: v for k, v in raw.items() if k not in KNOWN_KEYS}
        endpoints[name] = Endpoint(name=name, extra=extra, **known)
    return endpoints


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def _toml_key(k: str) -> str:
    return k if k.replace("-", "").replace("_", "").isalnum() else _toml_value(k)


def save(endpoints: dict[str, Endpoint], path: Path | str | None = None) -> Path:
    path = Path(path).expanduser() if path else DEFAULT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Ferry connections. Managed by the Ferry app; passwords live in the system keyring.", ""]
    for ep in endpoints.values():
        lines.append(f"[endpoints.{_toml_key(ep.name)}]")
        for f in fields(Endpoint):
            if f.name in ("name", "extra"):
                continue
            v = getattr(ep, f.name)
            if v is None or v == "" or v == f.default:
                if f.name not in ("type", "host", "user"):
                    continue
            lines.append(f"{f.name} = {_toml_value(v)}")
        for k, v in ep.extra.items():
            lines.append(f"{_toml_key(k)} = {_toml_value(v)}")
        lines.append("")
    path.write_text("\n".join(lines))
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return path


def bad_endpoint(host: str, user: str) -> str | None:
    """Why this host or user name can't be used, or None. Both end up as arguments of ssh and in URLs: a leading
    '-' would be read as an option, and spaces or control characters have no place in either (audit L4)."""
    for what, v in (("host", host or ""), ("user name", user or "")):
        if v.startswith("-"):
            return f"The {what} can't start with '-'."
        if any(ord(ch) < 32 for ch in v) or (what == "host" and any(ch.isspace() for ch in v)):
            return f"The {what} can't contain {'spaces or ' if what == 'host' else ''}control characters."
    if host and any(ch in host for ch in "/@?#"):
        return "Enter only the host name or IP address, without user@, a path or https://."
    return None
