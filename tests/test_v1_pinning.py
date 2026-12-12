"""1.0 alpha: the approved certificate is enforced on the connection that carries the password (audit H1).
These tests talk to a real local TLS server, not a fake."""
import datetime
import json
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
import requests

from ferry import trust


def make_cert(tmp_path, name):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subj).issuer_name(subj).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=5)).sign(key, hashes.SHA256()))
    pem = tmp_path / f"{name}.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
    return pem, trust.cert_fingerprint(cert.public_bytes(serialization.Encoding.DER))


class FakePVE(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps({"data": obj}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        FakePVE.seen.append((self.path, self.rfile.read(n).decode()))
        self._send({"ticket": "PVE:root@pam:TICKET", "CSRFPreventionToken": "csrf"})

    def do_GET(self):
        FakePVE.seen.append((self.path, self.headers.get("Cookie", "")))
        self._send({"version": "9.0.10"} if self.path.endswith("/version") else [])


@pytest.fixture
def server(tmp_path):
    pem, fp = make_cert(tmp_path, "pve-real")
    httpd = HTTPServer(("127.0.0.1", 0), FakePVE)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    FakePVE.seen = []
    yield httpd.server_address[1], fp, tmp_path
    httpd.shutdown()


def test_pinned_session_accepts_only_the_approved_certificate(server):
    port, fp, tmp = server
    ok = trust.pinned_session(fp).get(f"https://127.0.0.1:{port}/api2/json/version", timeout=5)
    assert ok.json()["data"]["version"] == "9.0.10"
    _, other = make_cert(tmp, "impostor")
    FakePVE.seen = []
    with pytest.raises(requests.exceptions.SSLError):
        trust.pinned_session(other).post(f"https://127.0.0.1:{port}/api2/json/access/ticket",
                                         data={"password": "secret"}, timeout=5)
    assert FakePVE.seen == []                      # refused during the handshake: the password never left
    with pytest.raises(requests.exceptions.SSLError):   # asking for verify=True must not weaken or bypass the pin
        trust.pinned_session(other).get(f"https://127.0.0.1:{port}/", verify=True, timeout=5)


def test_proxmox_password_login_runs_on_the_pinned_connection(server, monkeypatch):
    from ferry.config import Endpoint
    from ferry.connectors import proxmox

    port, fp, tmp = server
    ep = Endpoint(name="c", type="proxmox", host="127.0.0.1", user="root@pam", port=port)
    monkeypatch.setattr(Endpoint, "password", lambda self: "hunter2")
    import proxmoxer.backends.https as h

    def no_bare_post(*a, **k):
        raise AssertionError("login went through an unpinned requests.post")
    monkeypatch.setattr(h.requests, "post", no_bare_post)
    api = proxmox.make_api(ep, fp)
    assert api.version.get()["version"] == "9.0.10"
    assert FakePVE.seen[0][0].endswith("/access/ticket") and "hunter2" in FakePVE.seen[0][1]
    assert "PVEAuthCookie" in FakePVE.seen[1][1]
    # a changed certificate after approval: nothing is sent
    _, other = make_cert(tmp, "impostor2")
    FakePVE.seen = []
    with pytest.raises(requests.exceptions.SSLError):
        proxmox.make_api(ep, other)
    assert FakePVE.seen == []


def test_proxmox_token_calls_are_pinned_too(server, monkeypatch):
    from ferry.config import Endpoint
    from ferry.connectors import proxmox

    port, fp, tmp = server
    ep = Endpoint(name="c", type="proxmox", host="127.0.0.1", user="root@pam", port=port, auth="token",
                  token_id="root@pam!ferry")
    monkeypatch.setattr(Endpoint, "password", lambda self: "tok-secret")
    assert proxmox.make_api(ep, fp).version.get()["version"] == "9.0.10"
    _, other = make_cert(tmp, "impostor3")
    FakePVE.seen = []
    with pytest.raises(requests.exceptions.SSLError):
        proxmox.make_api(ep, other).version.get()
    assert FakePVE.seen == []


def test_winrm_sessions_get_the_pin_every_time_one_is_built():
    import winrm

    from ferry.connectors.hyperv import pin_winrm

    s = winrm.Session("https://10.0.0.9:5986/wsman", auth=("u", "p"), transport="ntlm",
                      server_cert_validation="ignore")
    pin_winrm(s, "AA:" * 31 + "AA")
    t = s.protocol.transport
    first = t.build_session()
    assert type(first.get_adapter("https://10.0.0.9:5986/")).__name__ == "PinnedAdapter"
    t.close_session()
    again = t.build_session()
    assert again is not first and type(again.get_adapter("https://x/")).__name__ == "PinnedAdapter"
