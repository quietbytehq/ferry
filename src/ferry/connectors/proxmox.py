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
        self.version = self.api.version.get().get("version", "?")
        self._ssh: SSH | None = None
        self._ssh_host = ep.host
        self.node = ep.node or self._default_node()
        if ep.node:
            self.set_node(ep.node)

    # ---- cluster ---------------------------------------------------------------
    def _default_node(self) -> str:
        nodes = self.nodes()
        local = [n for n in nodes if n.get("local")]
        online = [n for n in nodes if n["status"] == "online"]
        return (local or online or nodes)[0]["name"]

    def nodes(self) -> list[dict]:
        """Cluster nodes with status, cores, memory and IP."""
        status = self.api.cluster.status.get()
        ips = {e["name"]: e.get("ip") for e in status if e.get("type") == "node"}
        local = {e["name"] for e in status if e.get("type") == "node" and e.get("local")}
        out = []
        for r in self.api.cluster.resources.get(type="node"):
            out.append({
                "name": r["node"], "status": r.get("status", "unknown"), "cpus": int(r.get("maxcpu", 0)),
                "mem_total": int(r.get("maxmem", 0)), "mem_used": int(r.get("mem", 0)),
                "ip": ips.get(r["node"]), "local": r["node"] in local,
            })
        return sorted(out, key=lambda n: n["name"])

    def cluster_quorate(self) -> tuple[bool, str]:
        status = self.api.cluster.status.get()
        cl = [e for e in status if e.get("type") == "cluster"]
        if not cl:
            return True, "single node (no cluster)"
        c = cl[0]
        return bool(c.get("quorate")), f"cluster '{c.get('name')}', {c.get('nodes')} nodes"

    def set_node(self, name: str) -> None:
        if name == getattr(self, "node", None) and self._ssh is not None:
            return
        self.node = name
        ip = next((n["ip"] for n in self.nodes() if n["name"] == name), None)
        new_host = ip or self.ep.host
        if new_host != self._ssh_host and self._ssh:
            self._ssh.close()
            self._ssh = None
        self._ssh_host = new_host

    @property
    def ssh_host(self) -> str:
        return self._ssh_host

    def node_status(self) -> dict:
        st = self.api.nodes(self.node).status.get()
        return {"cpus": int(st.get("cpuinfo", {}).get("cpus", 0)), "mem_total": int(st["memory"]["total"]),
                "mem_free": int(st["memory"].get("available", st["memory"]["free"]))}

    def storage_status(self, storage: str) -> dict:
        return self.api.nodes(self.node).storage(storage).status.get()

    # ---- ssh -------------------------------------------------------------
    @property
    def ssh(self) -> SSH:
        if self._ssh is None:
            from ..paths import ferry_key

            key = self.ep.ssh_key or (str(ferry_key()) if ferry_key().exists() else None)
            self._ssh = SSH(self._ssh_host, self.ep.ssh_user or "root", self.ep.ssh_port, key)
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

    def create_vm(self, vmid: int, spec: VMSpec, storage: str, bridge: str, nic_model: str, keep_mac: bool,
                  extra: dict | None = None) -> None:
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
        params.update(extra or {})
        self.api.nodes(self.node).qemu.post(**params)
        self.wait_unlocked(vmid)

    def wait_unlocked(self, vmid: int, timeout: int = 120) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            cfg = self.api.nodes(self.node).qemu(vmid).config.get()
            if "lock" not in cfg:
                return
            time.sleep(2)

    def disk_format(self, storage: str) -> str:
        """qcow2 on file storages (NFS, dir, CIFS) so snapshots work; raw on block storages."""
        return "qcow2" if self.storage_type(storage) in ("dir", "nfs", "cifs", "glusterfs", "cephfs") else "raw"

    def import_disk(self, vmid: int, src_file: str, storage: str, fmt: str = "raw") -> str:
        """Import a raw file into storage; returns the new volume id."""
        q, st = shlex.quote(src_file), shlex.quote(storage)
        res = self.ssh.run(f"qm disk import {vmid} {q} {st} --format {fmt} 2>&1 || qm importdisk {vmid} {q} {st} --format {fmt}", timeout=None)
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

    # ---- config / agent / tasks -----------------------------------------------
    def config(self, vmid: int) -> dict:
        return self.api.nodes(self.node).qemu(vmid).config.get()

    def set_config(self, vmid: int, **kw) -> None:
        kw = {k: v for k, v in kw.items() if v is not None and v != ""}
        if kw:
            self.api.nodes(self.node).qemu(vmid).config.put(**kw)
            self.wait_unlocked(vmid)

    def shutdown(self, vmid: int, timeout: int = 300) -> None:
        self.api.nodes(self.node).qemu(vmid).status.shutdown.post(timeout=timeout, forceStop=0)
        deadline = time.time() + timeout + 30
        while time.time() < deadline:
            if self.status(vmid) == "stopped":
                return
            time.sleep(5)
        raise TimeoutError(f"VM {vmid} did not shut down within {timeout}s")

    def agent_exec(self, vmid: int, command: list[str], timeout: int = 120, with_code: bool = False):
        q = self.api.nodes(self.node).qemu(vmid).agent
        pid = q.exec.post(command=command)["pid"]
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = q("exec-status").get(pid=pid)
            if st.get("exited"):
                out = (st.get("out-data") or "") + (st.get("err-data") or "")
                return (int(st.get("exitcode", 0)), out) if with_code else out
            time.sleep(2)
        raise TimeoutError(f"guest command {command[0]} did not finish")

    def iso_storages(self) -> list[str]:
        out = [s["storage"] for s in self.api.nodes(self.node).storage.get(enabled=1, content="iso")]
        if not out:
            raise RuntimeError(f"No storage on {self.node} allows ISO images")
        return out

    def find_iso(self, storage: str, prefix: str) -> str | None:
        for item in self.api.nodes(self.node).storage(storage).content.get(content="iso"):
            name = item["volid"].split("/")[-1]
            if name.lower().startswith(prefix.lower()) and name.lower().endswith(".iso"):
                return item["volid"]
        return None

    def download_iso(self, storage: str, url: str, filename: str) -> str:
        return self.api.nodes(self.node).storage(storage)("download-url").post(content="iso", url=url, filename=filename)

    def wait_task(self, upid: str, timeout: int = 3600, ev=None) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.api.nodes(self.node).tasks(upid).status.get()
            if st.get("status") == "stopped":
                if st.get("exitstatus") != "OK":
                    raise RuntimeError(f"Proxmox task failed: {st.get('exitstatus')}")
                return
            if ev is not None and ev.is_cancelled():
                raise RuntimeError("Cancelled by user")
            time.sleep(3)
        raise TimeoutError("Proxmox task timed out")

    def close(self) -> None:
        if self._ssh:
            self._ssh.close()
