"""Signing in to the guest itself with a local administrator (Windows) password.

The guest agent is how Ferry normally works inside a VM, but a VM that never had the agent has no way in: someone
has to open the console, run the VirtIO installer and shut Windows down by hand. With the administrator password
Ferry does those steps itself over WinRM, the remote management service built into Windows.

Rules this module keeps:
  * the password lives in memory only, for one run; it is never written to the keyring, a config file, a log or
    a report, and it is wiped when the run ends (GuestLogin.forget);
  * HTTPS (5986) with the certificate pinned on that same connection when the guest offers it; otherwise HTTP
    (5985) with NTLM message encryption forced on, as Windows' own remoting does. Never Basic, never CredSSP;
  * read what it can, change only what the step needs: run the installer from Ferry's CD, shut Windows down.
"""

from __future__ import annotations

import re
import socket
import time
from dataclasses import dataclass, field

from .events import Events

TOOLS_EXE = "virtio-win-guest-tools.exe"

# Runs the installer from whichever CD drive holds it. 0 = installed, 3010 = installed, restart needed.
INSTALL_TOOLS_PS = r"""
$ProgressPreference = 'SilentlyContinue'
$exe = Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=5' | ForEach-Object { Join-Path ($_.DeviceID + '\') '%s' } |
       Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $exe) { 'FERRYTOOLS=NOCD'; exit 0 }
$p = Start-Process -FilePath $exe -ArgumentList '/install', '/quiet', '/norestart' -Wait -PassThru
'FERRYTOOLS=' + $p.ExitCode
""" % TOOLS_EXE

HOW_TO_ENABLE = ("On that Windows machine, in PowerShell as administrator, run:  Enable-PSRemoting -Force  "
                 "Use the built-in Administrator or a domain administrator: other local admin accounts are blocked "
                 "from remote administration by Windows (UAC) unless a policy allows them.")


@dataclass
class GuestLogin:
    """Address and administrator sign-in for one guest, for one run. repr() never shows the password."""
    host: str
    user: str
    password: str = field(repr=False)

    def forget(self) -> None:
        self.password = ""

    @property
    def usable(self) -> bool:
        return bool(self.host and self.user and self.password)


def _port_open(host: str, port: int, timeout: float = 4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class WindowsGuest:
    """A WinRM session to the guest. Raises TrustError for an unapproved HTTPS certificate (the GUI asks)."""

    def __init__(self, login: GuestLogin, session=None):
        self.login = login
        self.how = ""
        self.session = session or self._connect()

    def _connect(self):
        import winrm

        lg = self.login
        if _port_open(lg.host, 5986):
            from .connectors.hyperv import pin_winrm
            from .trust import check_tls

            pin = check_tls(lg.host, 5986)["fingerprint"]      # TrustError the first time: the user approves it
            s = winrm.Session(f"https://{lg.host}:5986/wsman", auth=(lg.user, lg.password), transport="ntlm",
                              server_cert_validation="ignore", operation_timeout_sec=120, read_timeout_sec=150)
            pin_winrm(s, pin)
            self.how = "HTTPS, certificate pinned"
            return s
        if _port_open(lg.host, 5985):
            self.how = "HTTP with NTLM message encryption"
            return winrm.Session(f"http://{lg.host}:5985/wsman", auth=(lg.user, lg.password), transport="ntlm",
                                 message_encryption="always", operation_timeout_sec=120, read_timeout_sec=150)
        raise RuntimeError(f"{lg.host} doesn't answer on the Windows remote management ports (5985/5986). "
                           + HOW_TO_ENABLE)

    def ps(self, script: str) -> str:
        try:
            r = self.session.run_ps(script)
        except Exception as e:  # noqa: BLE001
            text = str(e)
            if "credentials were rejected" in text or "401" in text or "Unauthorized" in text:
                raise RuntimeError(f"Windows on {self.login.host} refused the sign-in for {self.login.user}. Check the "
                                   "user name and password. " + HOW_TO_ENABLE) from None
            raise RuntimeError(f"Remote management on {self.login.host} failed: {text[:200]}") from None
        out = (r.std_out or b"").decode("utf-8", "replace")
        if r.status_code != 0 and not out.strip():
            raise RuntimeError(f"PowerShell on {self.login.host} failed: "
                               f"{(r.std_err or b'').decode('utf-8', 'replace')[:300]}")
        return out

    def check(self) -> str:
        """Sign in and say who we are; proves the address and the password before anything is changed."""
        out = self.ps("$ProgressPreference='SilentlyContinue'; 'FERRYWHO=' + $env:COMPUTERNAME + ' ' + "
                      "(Get-CimInstance Win32_OperatingSystem).Caption")
        m = re.search(r"FERRYWHO=(.+)", out)
        if not m:
            raise RuntimeError(f"Unexpected answer from {self.login.host}")
        return m.group(1).strip()

    def install_tools(self) -> int:
        out = self.ps(INSTALL_TOOLS_PS)
        m = re.search(r"FERRYTOOLS=(\S+)", out)
        if not m:
            raise RuntimeError("The VirtIO installer gave no answer")
        if m.group(1) == "NOCD":
            raise RuntimeError(f"Windows doesn't see a CD with {TOOLS_EXE} yet: the VM needs one full restart after "
                               "the CD was attached")
        code = int(m.group(1))
        if code not in (0, 3010):
            raise RuntimeError(f"{TOOLS_EXE} ended with code {code}; run it once by hand on the console to see why")
        return code

    def shutdown(self) -> None:
        try:
            self.ps("Stop-Computer -Force")
        except RuntimeError:
            pass          # the connection usually drops while Windows goes down

    def close(self) -> None:
        """End the session and wipe the copy of the password the WinRM library keeps."""
        try:
            t = self.session.protocol.transport
            t.close_session()
            t.password = ""
            self.session.protocol.password = ""
        except Exception:  # noqa: BLE001
            pass


def find_guest_ip(dst, cfg: dict) -> str | None:
    """Best effort: the IPv4 address the Proxmox node has seen for this VM's first network card (its neighbour
    table). Saves the user typing it; wrong or empty is harmless, they can correct the field."""
    m = re.search(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})", str(cfg.get("net0", "")))
    if not m:
        return None
    try:
        out = dst.ssh.run("ip -4 neigh show", check=False, timeout=15).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in str(out).splitlines():
        if m.group(1).lower() in line.lower() and "FAILED" not in line:
            return line.split()[0]
    return None


def wait_for(what: str, test, ev: Events, timeout: int, every: int = 10) -> bool:
    ev.stage(what)
    t0 = time.time()
    while time.time() - t0 < timeout:
        ev.check_cancel()
        try:
            if test():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    return False


def auto_prepare(dst, vmid: int, login: GuestLogin, ev: Events, guest_factory=WindowsGuest) -> str:
    """Everything before 'Apply', without the console: attach the CD and temporary disk, restart Windows through
    its own shutdown, run the VirtIO installer, wait until the guest agent shows the drivers are ready."""
    from .fixer import prepare
    from .winopt import MARKER, drivers_installed, ferry_temp_disk

    if dst.status(vmid) != "running":
        raise RuntimeError("Start the VM first: Ferry signs in to the running Windows")
    ev.stage(f"Signing in to Windows on {login.host}")
    g = guest_factory(login)
    try:
        return _auto_prepare(dst, vmid, login, ev, guest_factory, g)
    finally:
        getattr(g, "close", lambda: None)()


def _auto_prepare(dst, vmid, login, ev, guest_factory, g) -> str:
    from .fixer import prepare
    from .winopt import MARKER, drivers_installed, ferry_temp_disk

    who = g.check()
    ev.log(f"Signed in to {who} as {login.user} ({g.how})", "ok")
    cfg = dst.config(vmid)
    if MARKER + "=" not in str(cfg.get("description", "")) or not ferry_temp_disk(cfg):
        prepare(dst, vmid, False, ev)
        ev.log("virtio-win CD and temporary disk attached, guest agent switched on", "ok")
    if [k for k in dst.pending(vmid) if k != "description"]:
        ev.stage("Restarting Windows so it sees the CD drive and the guest agent device")
        g.shutdown()
        if not wait_for("Waiting for Windows to shut down", lambda: dst.status(vmid) == "stopped", ev, 600):
            raise RuntimeError("Windows didn't shut down within 10 minutes; nothing else was changed")
        dst.start(vmid)
        ev.log("VM started again", "ok")

        def back():
            nonlocal g
            getattr(g, "close", lambda: None)()
            g = guest_factory(login)
            g.check()
            return True
        if not wait_for("Waiting for Windows to come back", back, ev, 900, every=15):
            raise RuntimeError(f"Windows didn't answer on {login.host} within 15 minutes after the restart")
    ev.stage("Installing the VirtIO drivers and the guest agent inside Windows")
    code = g.install_tools()
    ev.log("VirtIO guest tools installed" + (" (Windows asks for a restart later)" if code == 3010 else ""), "ok")

    def ready():
        return dst.agent_ping(vmid) and drivers_installed(dst, vmid)[0]
    if not wait_for("Waiting for the guest agent and the disk driver", ready, ev, 600):
        raise RuntimeError("The tools are installed but the guest agent or the disk driver isn't ready yet. Click "
                           "'Check again' in a minute")
    ev.log("Guest agent answers and the VirtIO drivers are ready", "ok")
    return (f"Windows is ready for the switch. Ferry used the password of {login.user} on {who} for this step only "
            "and has forgotten it; change that password if anyone else may have seen it. Now check the changes "
            "and click Apply.")
