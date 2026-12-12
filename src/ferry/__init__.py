"""Ferry: carry virtual machines between VMware, Proxmox VE and Hyper-V."""

__version__ = "1.0.0a1"


def _no_proxy() -> None:
    """Ferry only talks to hypervisors on the local network, never to the internet. A system web proxy
    (Windows proxy settings, HTTPS_PROXY) can't reach those hosts and answers 403, so bypass it for
    every connection Ferry makes (Proxmox API, WinRM)."""
    import os

    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "*"


_no_proxy()
