"""Proxmox VE connector (destination side for phase 1).

REST API (proxmoxer) for inventory, storage and VM creation; SSH to the node
for the heavy lifting (pulling disks, `qm disk import`, `qemu-img compare`).
"""

from __future__ import annotations

import re
import shlex
import time

from proxmoxer import ProxmoxAPI

from ..config import Endpoint
from ..models import Firmware, OSFamily, VMSpec
from ..sshrun import SSH
from .base import Connector, StoragePool


class ProxmoxConnector(Connector):
    platform = "proxmox"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        self.api = ProxmoxAPI(
            ep.host, user=ep.user, password=ep.password(), port=ep.port or 8006, verify_ssl=ep.verify_ssl
        )
        self.node = ep.node or self.api.nodes.get()[0]["node"]
        self.version = self.api.version.get().get("version", "?")
        self._ssh: SSH | None = None

    # ---- ssh -------------------------------------------------------------
    @property
    def ssh(self) -> SSH:
        if self._ssh is None:
            self._ssh = SSH(self.ep.host, self.ep.ssh_user or "root", self.ep.ssh_port, self.ep.ssh_key)
        return self._ssh

    @property
    def staging_dir(self) -> str:
        return self.ep.staging_dir or "/var/lib/vz/ferry-staging"

    # ---- inventory ---------------------------------------------------------
    def list_vms(self) -> list[VMSpec]:
        out = []
        for vm in self.api.nodes(self.node).qemu.get():
            out.append(
                VMSpec(
                    name=vm.get("name", str(vm["vmid"])),
                    platform="proxmox",
                    cpus=int(vm.get("cpus", 1)),
                    cores_per_socket=int(vm.get("cpus", 1)),
                    memory_mb=int(vm.get("maxmem", 0)) // (1024 * 1024),
                    firmware=Firmware.BIOS,
                    os_family=OSFamily.OTHER,
                    guest_id="",
                    power_state="on" if vm.get("status") == "running" else "off",
                    has_snapshots=False,
                    warnings=["Proxmox as a source arrives in phase 2"],
                )
            )
        return out

    def get_vm(self, name: str) -> VMSpec:
        for vm in self.list_vms():
            if vm.name == name:
                return vm
        raise LookupError(f"VM '{name}' not found on {self.ep.name}")

    def vm_exists(self, name: str) -> bool:
        return any(v.get("name") == name for v in self.api.cluster.resources.get(type="vm"))

    def storage(self) -> list[StoragePool]:
        pools = []
        for s in self.api.nodes(self.node).storage.get(enabled=1):
            if "images" not in (s.get("content") or ""):
                continue
            pools.append(
                StoragePool(
                    name=s["storage"],
                    total_bytes=int(s.get("total", 0)),
                    free_bytes=int(s.get("avail", 0)),
                    kind=s.get("type", ""),
                    shared=bool(s.get("shared", 0)),
                )
            )
        return pools

    def bridges(self) -> list[str]:
        try:
            nets = self.api.nodes(self.node).network.get(type="any_bridge")
        except Exception:  # noqa: BLE001
            nets = [n for n in self.api.nodes(self.node).network.get() if n.get("type") in ("bridge", "OVSBridge")]
        return sorted(n["iface"] for n in nets)

    def storage_path(self, storage: str) -> str | None:
        """Filesystem path for directory-like storages (dir, nfs, cifs), else None."""
        cfg = self.api.storage(storage).get()
        return cfg.get("path") if cfg.get("type") in ("dir", "nfs", "cifs", "glusterfs", "cephfs") else None

    def storage_type(self, storage: str) -> str:
        return self.api.storage(storage).get().get("type", "")

    # ---- create / import ---------------------------------------------------
    def next_vmid(self) -> int:
        return int(self.api.cluster.nextid.get())

    def create_vm(self, vmid: int, spec: VMSpec, storage: str, bridge: str, nic_model: str, keep_mac: bool) -> None:
        params: dict = {
            "vmid": vmid,
            "name": re.sub(r"[^A-Za-z0-9.-]", "-", spec.name)[:63],
            "memory": spec.memory_mb,
            "cores": max(1, spec.cores_per_socket),
            "sockets": max(1, spec.cpus // max(1, spec.cores_per_socket)),
            "cpu": "x86-64-v2-AES",
            "ostype": "win10" if spec.os_family == OSFamily.WINDOWS else "l26",
            "scsihw": "virtio-scsi-single",
            "agent": "enabled=1",
            "description": f"Migrated by Ferry from {spec.platform} ({spec.guest_id})",
        }
        if spec.firmware == Firmware.UEFI:
            params["bios"] = "ovmf"
            params["machine"] = "q35"
            params["efidisk0"] = f"{storage}:1,efitype=4m,pre-enrolled-keys=0"
        for i, nic in enumerate(spec.nics):
            mac = f"={nic.mac}" if keep_mac and nic.mac else ""
            params[f"net{i}"] = f"{nic_model}{mac},bridge={bridge}"
        self.api.nodes(self.node).qemu.post(**params)
        self.wait_unlocked(vmid)

    def wait_unlocked(self, vmid: int, timeout: int = 120) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            cfg = self.api.nodes(self.node).qemu(vmid).config.get()
            if "lock" not in cfg:
                return
            time.sleep(2)

    def import_disk(self, vmid: int, src_file: str, storage: str) -> str:
        """Import a raw file into storage; returns the new volume id."""
        q = shlex.quote(src_file)
        res = self.ssh.run(f"qm disk import {vmid} {q} {shlex.quote(storage)} --format raw 2>&1 || qm importdisk {vmid} {q} {shlex.quote(storage)} --format raw", timeout=None)
        m = re.search(r"'unused\d+:([^']+)'", res.stdout) or re.search(r"as '([^']+)'", res.stdout)
        if not m:
            raise RuntimeError(f"Could not find imported volume in output:\n{res.stdout[-800:]}")
        return m.group(1)

    def attach_disk(self, vmid: int, slot: str, volid: str) -> None:
        self.api.nodes(self.node).qemu(vmid).config.put(**{slot: volid})

    def set_boot(self, vmid: int, slot: str) -> None:
        self.api.nodes(self.node).qemu(vmid).config.put(boot=f"order={slot}")

    def volume_path(self, volid: str) -> str:
        return self.ssh.run(f"pvesm path {shlex.quote(volid)}").stdout.strip()

    # ---- power / health -----------------------------------------------------
    def start(self, vmid: int) -> None:
        self.api.nodes(self.node).qemu(vmid).status.start.post()

    def stop(self, vmid: int) -> None:
        self.api.nodes(self.node).qemu(vmid).status.stop.post()

    def status(self, vmid: int) -> str:
        return self.api.nodes(self.node).qemu(vmid).status.current.get().get("status", "?")

    def agent_ping(self, vmid: int) -> bool:
        try:
            self.api.nodes(self.node).qemu(vmid).agent.ping.post()
            return True
        except Exception:
            return False

    def close(self) -> None:
        if self._ssh:
            self._ssh.close()
