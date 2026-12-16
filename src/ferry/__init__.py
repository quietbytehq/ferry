"""Ferry: carry virtual machines between VMware, Proxmox VE and Hyper-V."""

__version__ = "1.0.0a3"


def _no_proxy() -> None:
    """Ferry only talks to hypervisors on the local network, never to the internet. A system web proxy
    (Windows proxy settings, HTTPS_PROXY) can't reach those hosts and answers 403, so bypass it for
    every connection Ferry makes (Proxmox API, WinRM)."""
    import os

    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"


def _private_files() -> None:
    """Reports, logs and trust files describe the infrastructure: readable by this user only. A umask covers
    every file and folder Ferry creates, with no moment where a new file is world-readable (audit L1)."""
    import os

    if os.name != "nt":
        os.umask(0o077)


_no_proxy()
_private_files()
