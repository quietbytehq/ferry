"""Ferry's own SSH key, and installing / removing it on Proxmox without ssh-copy-id.

The private key is encrypted with a random passphrase kept in the system
keyring, so a copied key file alone is useless. On a Proxmox cluster
/root/.ssh/authorized_keys is shared by every node (it lives in /etc/pve), so
installing the key once covers the whole cluster, and removing it does too.
"""

from __future__ import annotations

import os
import secrets
import shlex

from .paths import WINDOWS, ferry_key

PASSPHRASE_NAME = "__ferry_ssh_key__"


def key_passphrase(create: bool = False) -> str | None:
    from .config import ConfigError, get_secret, set_secret

    try:
        pw = get_secret(PASSPHRASE_NAME)
    except ConfigError:
        if create:
            raise
        return None
    if pw is None and create:
        pw = secrets.token_urlsafe(32)
        set_secret(PASSPHRASE_NAME, pw)
    return pw


def _write_private(path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    if not WINDOWS:
        os.chmod(path, 0o600)


def ensure_key() -> tuple[str, str]:
    """Create Ferry's ed25519 key if needed (or encrypt an older plain one). Returns (path, public key line)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = ferry_key()
    pub = priv.with_suffix(".pub")
    passphrase = key_passphrase(create=True).encode()
    enc = serialization.BestAvailableEncryption(passphrase)
    if not priv.exists():
        priv.parent.mkdir(parents=True, exist_ok=True)
        k = Ed25519PrivateKey.generate()
        _write_private(priv, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, enc))
        line = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
        pub.write_text(f"{line} ferry\n")
    else:
        raw = priv.read_bytes()
        try:  # v0.6 keys were stored without a passphrase: encrypt them in place, same key
            k = serialization.load_ssh_private_key(raw, password=None)
            _write_private(priv, k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, enc))
        except (TypeError, ValueError):
            pass  # already encrypted
    return str(priv), pub.read_text().strip()


def _password_client(host: str, user: str, password: str, port: int):
    from .trust import connect_ssh, paramiko_client

    c = paramiko_client(port)
    connect_ssh(c, host, port, username=user, password=password, look_for_keys=False, allow_agent=False, timeout=20)
    return c


def _key_client(host: str, user: str, port: int):
    from .trust import connect_ssh, paramiko_client

    priv, _ = ensure_key()
    c = paramiko_client(port)
    connect_ssh(c, host, port, username=user, key_filename=priv, passphrase=key_passphrase(),
                look_for_keys=False, allow_agent=False, timeout=20)
    return c


def _run(c, cmd: str) -> str:
    _, out, err = c.exec_command(cmd, timeout=30)
    if out.channel.recv_exit_status() != 0:
        raise RuntimeError(err.read().decode(errors="replace")[:300] or "command failed")
    return out.read().decode(errors="replace")


def install_key(host: str, user: str, password: str, port: int = 22) -> str:
    """Add Ferry's public key to authorized_keys (using the password once), then test the key.

    The host's identity is checked first (trust on first use), so the password is never sent to an impostor."""
    priv, pub = ensure_key()
    c = _password_client(host, user, password, port)
    try:
        q = shlex.quote(pub)
        _run(c, f"umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; "
                f"grep -qxF {q} ~/.ssh/authorized_keys || echo {q} >> ~/.ssh/authorized_keys")
    finally:
        c.close()
    _key_client(host, user, port).close()
    return priv


def remove_key(host: str, user: str, port: int = 22) -> str:
    """Remove Ferry's public key from the host's authorized_keys (on a cluster: from every node)."""
    _, pub = ensure_key()
    c = _key_client(host, user, port)
    try:
        q = shlex.quote(pub)
        # write back through the file (on Proxmox it is a link into the cluster filesystem)
        _run(c, f"umask 077; t=$(mktemp); grep -vxF {q} ~/.ssh/authorized_keys > \"$t\"; "
                f"cat \"$t\" > ~/.ssh/authorized_keys; rm -f \"$t\"")
    finally:
        c.close()
    return "removed"


def forget_local_key() -> None:
    from .config import delete_secret

    for p in (ferry_key(), ferry_key().with_suffix(".pub")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    delete_secret(PASSPHRASE_NAME)
