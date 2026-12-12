"""Trust on first use for server certificates and SSH host keys.

Lab hypervisors use self-signed certificates and their host keys are in no
known_hosts file, so normal verification fails. Instead of accepting anything,
Ferry shows the fingerprint the first time it meets a host, remembers what
you approve, and refuses with a warning if it ever changes.

  * TLS certificates -> trusted_certs.json in Ferry's config folder
  * SSH host keys    -> Ferry's own known_hosts (OpenSSH format, also used by the ssh client)
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import ssl
import time
from pathlib import Path

from .paths import config_dir, known_hosts


class TrustError(Exception):
    """A host Ferry has not been told to trust yet, or whose identity changed."""

    def __init__(self, kind: str, host: str, port: int, fingerprint: str, changed: bool = False,
                 old: str | None = None, data: dict | None = None):
        self.kind, self.host, self.port = kind, host, port
        self.fingerprint, self.changed, self.old = fingerprint, changed, old
        self.data = data or {}
        what = "certificate" if kind == "tls" else "SSH host key"
        if changed:
            msg = (f"The {what} of {host}:{port} has CHANGED (now {fingerprint}, was {old}). "
                   "This can mean someone is intercepting the connection, or the server was reinstalled.")
        else:
            msg = f"First connection to {host}:{port}: confirm its {what} ({fingerprint})."
        super().__init__(msg)


# ---------------------------------------------------------------- TLS
def _store_path() -> Path:
    return config_dir() / "trusted_certs.json"


def _load() -> dict:
    try:
        return json.loads(_store_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2))
    try:
        p.chmod(0o600)
    except OSError:
        pass


def tune_ciphers(ctx: ssl.SSLContext, legacy: bool) -> None:
    """Cipher policy for connections to hypervisors.

    Python's built-in list offers only ECDHE/DHE suites. vCenter/ESXi 5.5 and 6.0 accept
    TLS 1.2 only with RSA key exchange (e.g. AES256-GCM-SHA384), so the handshake is
    dropped with UNEXPECTED_EOF. OpenSSL's own DEFAULT list includes those suites while
    keeping TLS 1.2 as the minimum. Legacy mode also allows TLS 1.0/1.1, weak keys and
    servers without secure renegotiation (ESX/ESXi 3.x-5.x)."""
    if legacy:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.set_ciphers("ALL:!aNULL:!eNULL:@SECLEVEL=0")
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
    else:
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_ciphers("DEFAULT:!aNULL:!eNULL")


def fetch_cert(host: str, port: int, legacy: bool = False, timeout: float = 10) -> bytes:
    """The server's certificate (DER), fetched without verification so it can be shown and pinned."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    tune_ciphers(ctx, legacy)
    with socket.create_connection((host, port), timeout=timeout) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
        der = s.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError(f"{host}:{port} sent no certificate")
    return der


def cert_fingerprint(der: bytes) -> str:
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def spki_pin(der: bytes) -> str:
    """sha256//<base64> of the public key, the form curl's --pinnedpubkey takes."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    pub = x509.load_der_x509_certificate(der).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return "sha256//" + base64.b64encode(hashlib.sha256(pub).digest()).decode()


def check_tls(host: str, port: int, legacy: bool = False) -> dict:
    """Raise TrustError unless this host's current certificate is the one the user approved.

    Returns {"fingerprint", "spki"} for a trusted host."""
    der = fetch_cert(host, port, legacy)
    fp = cert_fingerprint(der)
    key = f"{host}:{port}"
    saved = _load().get(key)
    if saved is None:
        raise TrustError("tls", host, port, fp, data={"spki": spki_pin(der)})
    if saved.get("fingerprint") != fp:
        raise TrustError("tls", host, port, fp, changed=True, old=saved.get("fingerprint"), data={"spki": spki_pin(der)})
    return saved


# ---------------------------------------------------------------- pinning on the real connection
def hex_fingerprint(fp: str) -> str:
    """'AA:BB:…' as the bare lowercase hex that urllib3 and pyVmomi take."""
    return fp.replace(":", "").lower()


def pinned_adapter(fingerprint: str, legacy: bool = False):
    """A requests adapter whose every connection must present exactly the approved certificate.

    check_tls() alone looks at the certificate on a separate connection; this checks it on the connection that
    carries the password, the token and the data (audit H1). CA verification is off on purpose: the pin is
    stricter, and these hosts are self-signed."""
    from requests.adapters import HTTPAdapter

    pin = hex_fingerprint(fingerprint)

    class PinnedAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **kw):
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            tune_ciphers(ctx, legacy)
            kw.update(ssl_context=ctx, assert_fingerprint=pin, assert_hostname=False)
            return super().init_poolmanager(connections, maxsize, block, **kw)

        def proxy_manager_for(self, *a, **kw):   # a proxy would end the TLS session somewhere else
            raise RuntimeError("Pinned connections don't go through a proxy")

        def send(self, request, **kw):
            kw["verify"] = False                 # the fingerprint check replaces it; see init_poolmanager
            return super().send(request, **kw)

    return PinnedAdapter()


def pinned_session(fingerprint: str, legacy: bool = False):
    import requests

    s = requests.Session()
    s.trust_env = False
    s.mount("https://", pinned_adapter(fingerprint, legacy))
    return s


# ---------------------------------------------------------------- SSH
def ssh_host_entry(host: str, port: int) -> str:
    return host if int(port) == 22 else f"[{host}]:{port}"


def ssh_fingerprint(key) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


class AskPolicy:
    """Paramiko policy: unknown host keys raise TrustError instead of being accepted."""

    def __init__(self, port: int):
        self.port = port

    def missing_host_key(self, client, hostname, key):
        raise TrustError("ssh", hostname, self.port, ssh_fingerprint(key),
                         data={"key_type": key.get_name(), "key_b64": key.get_base64()})


def paramiko_client(port: int):
    """An SSH client that trusts only keys in Ferry's known_hosts and asks about new ones."""
    import paramiko

    c = paramiko.SSHClient()
    kh = known_hosts()
    kh.parent.mkdir(parents=True, exist_ok=True)
    if kh.exists():
        c.load_host_keys(str(kh))
    c.set_missing_host_key_policy(AskPolicy(port))
    return c


def connect_ssh(client, host: str, port: int, **kw) -> None:
    """client.connect(), turning a changed host key into TrustError."""
    import paramiko

    try:
        client.connect(host, port=port, **kw)
    except paramiko.BadHostKeyException as e:
        raise TrustError("ssh", host, port, ssh_fingerprint(e.key), changed=True,
                         old=ssh_fingerprint(e.expected_key),
                         data={"key_type": e.key.get_name(), "key_b64": e.key.get_base64()}) from e
    except (paramiko.AuthenticationException, paramiko.SSHException) as e:
        text = str(e)
        if isinstance(e, paramiko.AuthenticationException) or "No authentication methods" in text:
            user = kw.get("username") or "root"
            raise RuntimeError(
                f"Ferry can't log in to {user}@{host} over SSH ({text}). Ferry needs SSH to the Proxmox node for some "
                "steps (copying disks, checking the virtio-win ISO). In Connections, select this Proxmox connection "
                "and click 'Set up SSH key' once (it asks for the root password one time and works for every node of "
                "the cluster), then try again. The Snap and Windows versions keep their own key, so do this once in "
                "each copy of Ferry you use.") from e
        raise


# ---------------------------------------------------------------- accept
def accept(err: TrustError) -> None:
    """Remember what the user approved (replacing any old entry for that host)."""
    if err.kind == "tls":
        data = _load()
        data[f"{err.host}:{err.port}"] = {"fingerprint": err.fingerprint, "spki": err.data.get("spki"),
                                          "approved": time.strftime("%Y-%m-%d %H:%M")}
        _save(data)
        return
    kh = known_hosts()
    kh.parent.mkdir(parents=True, exist_ok=True)
    entry = ssh_host_entry(err.host, err.port)
    lines = kh.read_text().splitlines() if kh.exists() else []
    keep = [ln for ln in lines if ln.split(" ", 1)[0] != entry]
    keep.append(f"{entry} {err.data['key_type']} {err.data['key_b64']}")
    kh.write_text("\n".join(keep) + "\n")
    try:
        kh.chmod(0o600)
    except OSError:
        pass
