from __future__ import annotations

from ..config import Endpoint


def connect(ep: Endpoint):
    """Return a connected connector for an endpoint."""
    if ep.type == "vmware":
        from .vmware import VMwareConnector
        return VMwareConnector(ep)
    if ep.type == "esxssh":
        from .esxssh import ESXSSHConnector
        return ESXSSHConnector(ep)
    if ep.type == "proxmox":
        from .proxmox import ProxmoxConnector
        return ProxmoxConnector(ep)
    if ep.type == "hyperv":
        from .hyperv import HyperVConnector
        return HyperVConnector(ep)
    raise ValueError(f"Unknown endpoint type {ep.type}")
