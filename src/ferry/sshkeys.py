"""Ferry's own SSH key, and installing it on Proxmox without ssh-copy-id.

On a Proxmox cluster /root/.ssh/authorized_keys is shared by every node
(it lives in /etc/pve), so installing the key once covers the whole cluster."""

from __future__ import annotations

import os
import shlex

from .paths import WINDOWS, ferry_key


def ensure_key() -> tuple[str, str]:
    """Create Ferry's ed25519 key if needed. Returns (private key path, public key line)."""
    priv = ferry_key()
    pub = priv.with_suffix(".pub")
    if not priv.exists():
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        priv.parent.mkdir(parents=True, exist_ok=True)
        k = Ed25519PrivateKey.generate()
        data = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
        fd = os.open(priv, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        line = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
        pub.write_text(f"{line} ferry\n")
        if not WINDOWS:
            os.chmod(priv, 0o600)
    return str(priv), pub.read_text().strip()


def install_key(host: str, user: str, password: str, port: int = 22) -> str:
    """Add Ferry's public key to the host's authorized_keys (using the password once), then test the key."""
    import paramiko

    priv, pub = ensure_key()
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(host, port=port, username=user, password=password, look_for_keys=False, allow_agent=False, timeout=20)
    try:
        q = shlex.quote(pub)
        cmd = (f"umask 077; mkdir -p ~/.ssh; touch ~/.ssh/authorized_keys; "
               f"grep -qxF {q} ~/.ssh/authorized_keys || echo {q} >> ~/.ssh/authorized_keys")
        _, out, err = c.exec_command(cmd, timeout=30)
        if out.channel.recv_exit_status() != 0:
            raise RuntimeError(err.read().decode(errors="replace")[:300] or "could not write authorized_keys")
    finally:
        c.close()
    t = paramiko.SSHClient()
    t.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    t.connect(host, port=port, username=user, key_filename=priv, look_for_keys=False, allow_agent=False, timeout=20)
    t.close()
    return priv
