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


# proxmoxer's default is 5 s: too short when a node is busy or a storage (NFS, PBS) is slow to answer
API_TIMEOUT = 60


def make_api(ep: Endpoint, pin: str | None) -> ProxmoxAPI:
    """The API client. With a pin (self-signed host the user approved), every connection, the password login
    included, must present exactly that certificate (audit H1)."""
    port = ep.port or 8006
    if ep.auth == "token":
        if not ep.token_id or "!" not in ep.token_id:
            raise ValueError("API token id must look like user@realm!tokenname")
        tuser, _, tname = ep.token_id.partition("!")
        api = ProxmoxAPI(ep.host, user=tuser, token_name=tname, token_value=ep.password(), port=port,
                         verify_ssl=ep.verify_ssl, timeout=API_TIMEOUT)
        if pin:
            from ..trust import pinned_adapter

            api._store["session"].mount("https://", pinned_adapter(pin))
        return api
    if not pin:
        return ProxmoxAPI(ep.host, user=ep.user, password=ep.password(), port=port, verify_ssl=ep.verify_ssl,
                          timeout=API_TIMEOUT)
    from proxmoxer.backends import https as pve_https

    from ..trust import pinned_adapter, pinned_session

    class PinnedTicketAuth(pve_https.ProxmoxHTTPAuth):
        """proxmoxer logs in with a bare requests.post (no session to pin), so the login is redone here over a
        pinned session: the password and later the ticket never leave on an unchecked connection."""

        def __init__(self, username, password, base_url, timeout):
            pve_https.ProxmoxHTTPAuthBase.__init__(self, timeout=timeout, verify_ssl=False)
            self.base_url, self.username, self.pve_auth_ticket = base_url, username, ""
            self._http = pinned_session(pin)
            self._get_new_tokens(password=password)

        def _get_new_tokens(self, password=None, otp=None, otptype=None):
            r = self._http.post(self.base_url + "/access/ticket", timeout=self.timeout,
                                data={"username": self.username, "password": password or self.pve_auth_ticket})
            if r.status_code != 200:
                raise pve_https.AuthenticationError(
                    f"Couldn't authenticate user: {self.username} to {self.base_url}/access/ticket code: {r.status_code}")
            data = r.json()["data"]
            if data.get("NeedTFA") is not None:
                raise pve_https.AuthenticationError(
                    "This account needs two-factor authentication: use an API token for Ferry instead")
            self.birth_time = time.monotonic()
            self.pve_auth_ticket, self.csrf_prevention_token = data["ticket"], data["CSRFPreventionToken"]

    # built with a placeholder token so proxmoxer opens no connection of its own; the real login is PinnedTicketAuth
    api = ProxmoxAPI(ep.host, user=ep.user, token_name="-", token_value="-", port=port, verify_ssl=False,
                     timeout=API_TIMEOUT)
    sess = api._store["session"]
    sess.mount("https://", pinned_adapter(pin))
    auth = PinnedTicketAuth(ep.user, ep.password(), api._backend.get_base_url(), API_TIMEOUT)
    api._backend.auth = auth
    sess.auth = auth
    return api


class ProxmoxConnector(Connector):
    platform = "proxmox"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        pin = None
        if not ep.verify_ssl:
            from ..trust import check_tls

            # approved certificate only; the same fingerprint is then enforced on every API connection below
            pin = check_tls(ep.host, ep.port or 8006)["fingerprint"]
        self.api = make_api(ep, pin)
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

    def audit_data(self) -> tuple[list[dict], dict[str, dict]]:
        """Read-only: every QEMU VM on the cluster with its config, and each online node's threads and CPU model."""
        nodes: dict[str, dict] = {}
        for r in self.api.cluster.resources.get(type="node"):
            if r.get("status") != "online":
                continue
            try:
                ci = self.api.nodes(r["node"]).status.get().get("cpuinfo", {})
                nodes[r["node"]] = {"cpus": int(ci.get("cpus") or r.get("maxcpu", 0)), "model": ci.get("model", ""),
                                    "flags": ci.get("flags", "")}
            except Exception:  # noqa: BLE001
                nodes[r["node"]] = {"cpus": int(r.get("maxcpu", 0)), "model": "", "flags": ""}
        vms = []
        for r in self.api.cluster.resources.get(type="vm"):
            if r.get("type") != "qemu" or r.get("node") not in nodes:
                continue
            cfg = self.api.nodes(r["node"]).qemu(r["vmid"]).config.get()
            cfg.pop("digest", None)
            vms.append({"node": r["node"], "vmid": int(r["vmid"]), "status": r.get("status", ""), "cfg": cfg})
        return vms, nodes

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

    def running_vcpus(self, node: str | None = None) -> int:
        """vCPUs of the VMs running on a node now."""
        node = node or self.node
        return sum(int(r.get("maxcpu", 0) or 0) for r in self.api.cluster.resources.get(type="vm")
                   if r.get("node") == node and r.get("status") == "running" and r.get("type") == "qemu")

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
            from ..paths import ferry_key, resolve_key

            key = resolve_key(self.ep.ssh_key) or (str(ferry_key()) if ferry_key().exists() else None)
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
                  extra: dict | None = None, keep_sockets: bool = False) -> None:
        from ..naming import cpu_topology, proxmox_name, proxmox_ostype, valid_mac

        sockets, cores = cpu_topology(spec.cpus, spec.cores_per_socket, keep_sockets)
        params: dict = {
            "vmid": vmid,
            "name": proxmox_name(spec.name),
            "memory": spec.memory_mb,
            "cores": cores,
            "sockets": sockets,
            "cpu": "x86-64-v2-AES",
            "ostype": proxmox_ostype(spec),
            "scsihw": "virtio-scsi-single",
            "agent": "enabled=1",
            "description": f"Migrated by Ferry from {spec.platform} ({spec.guest_id})",
        }
        if sockets > 1:
            params["numa"] = 1   # several sockets: give the guest the matching NUMA layout
        if spec.firmware == Firmware.UEFI:
            params["bios"] = "ovmf"
            params["machine"] = "q35"
            params["efidisk0"] = f"{storage}:1,efitype=4m,pre-enrolled-keys=0"
        for i, nic in enumerate(spec.nics):
            mac = valid_mac(nic.mac) if keep_mac else None
            params[f"net{i}"] = f"{nic_model}{'=' + mac if mac else ''},bridge={bridge}"
        params.update(extra or {})
        self.api.nodes(self.node).qemu.post(**params)
        self.wait_unlocked(vmid)

    def create_vm_retry(self, spec: VMSpec, storage: str, bridge: str, nic_model: str, keep_mac: bool,
                        extra: dict | None = None, tries: int = 5, keep_sockets: bool = False) -> int:
        """Create the VM on the next free ID, retrying if another migration took that ID first."""
        last = None
        for _ in range(tries):
            vmid = self.next_vmid()
            try:
                self.create_vm(vmid, spec, storage, bridge, nic_model, keep_mac, extra, keep_sockets)
                return vmid
            except Exception as e:  # noqa: BLE001
                if "already exists" not in str(e):
                    raise
                last = e
                time.sleep(1)
        raise RuntimeError(f"Could not get a free VM ID: {last}")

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

    def storage_kind(self, storage: str) -> str:
        """The storage type (lvmthin, zfspool, nfs, dir…)."""
        try:
            return str(self.api.storage(storage).get().get("type", ""))
        except Exception:  # noqa: BLE001
            return ""

    def alloc_volume(self, vmid: int, storage: str, size_bytes: int, fmt: str = "raw") -> str:
        """Create an empty volume owned by the VM; returns its volume id. Size is rounded up to whole KiB."""
        content = self.api.nodes(self.node).storage(storage).content
        taken = {str(c.get("volid", "")).split(":", 1)[-1].split("/")[-1] for c in content.get(vmid=vmid)}
        n = 0
        while f"vm-{vmid}-disk-{n}" in taken:
            n += 1
        kib = -(-int(size_bytes) // 1024)   # the API takes plain kilobytes (pattern \d+[MG]?; a "K" suffix is rejected)
        return str(content.post(vmid=vmid, filename=f"vm-{vmid}-disk-{n}", size=str(kib), format=fmt))

    def thin_zeroing(self, storage: str) -> bool:
        """Do unwritten blocks of a new volume read as zeros? LVM-thin pools only guarantee it with zeroing
        on (the default); unknown counts as no, so Ferry then writes every block."""
        try:
            cfg = self.api.storage(storage).get()
            if cfg.get("type") != "lvmthin":
                return True
            lv = shlex.quote(f"{cfg['vgname']}/{cfg['thinpool']}")
            r = self.ssh.run(f"lvs --noheadings -o zero {lv}", check=False, timeout=30)
            return r.code == 0 and r.stdout.strip() == "zero"
        except Exception:  # noqa: BLE001
            return False

    def import_disk(self, vmid: int, src_file: str, storage: str, fmt: str = "raw", ev=None, alongside: str | None = None) -> str:
        """Import a raw file into storage; returns the new volume id. Cancel stops it.
        `alongside`: a command run in parallel with the import (e.g. checksumming the same file)."""
        q, st = shlex.quote(src_file), shlex.quote(storage)
        before = self._unused(vmid)
        imp = f"{{ qm disk import {vmid} {q} {st} --format {fmt} 2>&1 || qm importdisk {vmid} {q} {st} --format {fmt}; }}"
        if alongside:
            imp = f"{{ {alongside}; }} & bg=$!; {imp}; rc=$?; wait $bg; exit $rc"  # the caller checks the side result
        res = self.ssh.run_cancellable(imp, ev)
        vol = parse_import_output(res.stdout)
        if vol:
            return vol
        # the message wording differs between Proxmox versions: ask the VM config instead
        new = [v for k, v in self._unused(vmid).items() if before.get(k) != v]
        if len(new) == 1:
            return new[0]
        tail = [ln for ln in res.stdout.splitlines() if ln.strip() and not ln.startswith("transferred ")][-6:]
        raise RuntimeError("Could not find the imported volume. Last output of qm disk import: " + " | ".join(tail)[:400])

    def _unused(self, vmid: int) -> dict:
        cfg = self.api.nodes(self.node).qemu(vmid).config.get()
        return {k: str(v).split(",")[0] for k, v in cfg.items() if re.fullmatch(r"unused\d+", k)}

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
    def pending(self, vmid: int) -> list[str]:
        """Config keys whose change waits for the VM's next full power-off and start."""
        out = []
        for item in self.api.nodes(self.node).qemu(vmid).pending.get():
            if "pending" in item or item.get("delete"):
                out.append(str(item.get("key")))
        return out

    def config(self, vmid: int) -> dict:
        return self.api.nodes(self.node).qemu(vmid).config.get()

    def set_config(self, vmid: int, **kw) -> None:
        kw = {k: v for k, v in kw.items() if v is not None and v != ""}
        if kw:
            self.api.nodes(self.node).qemu(vmid).config.put(**kw)
            self.wait_unlocked(vmid)

    def shutdown(self, vmid: int, timeout: int = 300) -> None:
        """Clean shutdown. With the guest agent switched on in the config Proxmox only asks the agent, so a VM whose
        agent is switched on but not installed (common after a VMware move) would never stop: press the virtual
        power button (ACPI) instead, as Proxmox does when the agent is off."""
        vm = self.api.nodes(self.node).qemu(vmid)
        try:
            current = vm.config.get(current=1)
        except Exception:  # noqa: BLE001
            current = {}
        agent = str(current.get("agent", "0") or "0")
        if (agent.startswith("1") or "enabled=1" in agent) and not self.agent_ping(vmid):
            try:
                vm.monitor.post(command="system_powerdown")
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(
                    f"VM {vmid}: the guest agent is switched on but doesn't answer, and the power button could not be "
                    f"pressed ({str(e)[:120]}). Shut Windows down from inside the VM, then try again") from e
        else:
            vm.status.shutdown.post(timeout=timeout, forceStop=0)
        deadline = time.time() + timeout + 30
        while time.time() < deadline:
            if self.status(vmid) == "stopped":
                return
            time.sleep(5)
        raise TimeoutError(
            f"VM {vmid} did not shut down within {timeout}s, so nothing was changed and it is still running. Windows "
            "ignores the virtual power button when nobody is logged in on Windows Server (and some locked-down "
            "PCs), or while an update or a dialog blocks it. Log in on the VM's console in Proxmox and shut Windows "
            "down from the Start menu, or install the guest agent (virtio-win-guest-tools.exe) and restart the VM "
            "once, then try again")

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
            raise RuntimeError(f"No storage on {self.node} holds ISO images. In Proxmox, Datacenter → Storage: add one or tick \"ISO image\" under Content on an existing storage, then try again")
        return out

    def find_iso(self, storage: str, prefix: str) -> str | None:
        for item in self.api.nodes(self.node).storage(storage).content.get(content="iso"):
            name = item["volid"].split("/")[-1]
            if name.lower().startswith(prefix.lower()) and name.lower().endswith(".iso"):
                return item["volid"]
        return None

    def find_iso_anywhere(self, prefix: str) -> str | None:
        """An ISO whose name starts with `prefix` on any ISO storage this node can reach (newest name wins)."""
        found = []
        for st in self.iso_storages():
            try:
                hit = self.find_iso(st, prefix)
            except Exception:  # noqa: BLE001  (a storage that doesn't answer, e.g. an NFS server that is down)
                continue
            if hit:
                found.append(hit)
        return sorted(found, key=lambda v: v.split("/")[-1])[-1] if found else None

    def upload_iso(self, storage: str, path, filename: str) -> str:
        """Upload an ISO from this computer to an ISO storage; returns the task id."""
        with open(path, "rb") as f:
            return self.api.nodes(self.node).storage(storage).upload.post(content="iso", filename=(filename, f))

    def backup_storages(self) -> list[tuple[str, str]]:
        """(storage, type) of the storages that take backups, Proxmox Backup Server first."""
        out = [(s["storage"], s.get("type", "")) for s in self.api.nodes(self.node).storage.get(enabled=1, content="backup")]
        return sorted(out, key=lambda x: (x[1] != "pbs", x[0]))

    def backup(self, vmid: int, storage: str, ev=None) -> str:
        """Back up a VM with vzdump in stop mode; waits and returns the backup's volume id."""
        started = time.time()
        args = {"vmid": vmid, "storage": storage, "mode": "stop", "compress": "zstd",
                "notes-template": "Ferry: before Optimize ({{guestname}})"}   # the API spells it with a hyphen
        try:
            upid = self.api.nodes(self.node).vzdump.post(**args)
        except Exception as e:  # noqa: BLE001
            if "notes" not in str(e):
                raise
            args.pop("notes-template")      # an older Proxmox without backup notes: back up without them
            upid = self.api.nodes(self.node).vzdump.post(**args)
        self.wait_task(upid, timeout=6 * 3600, ev=ev)
        items = [c for c in self.api.nodes(self.node).storage(storage).content.get(content="backup", vmid=vmid)
                 if int(c.get("ctime", 0)) >= int(started) - 120]
        if not items:
            raise RuntimeError(f"The backup task finished but no new backup of VM {vmid} shows on {storage}")
        return max(items, key=lambda c: int(c.get("ctime", 0)))["volid"]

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
                try:                                  # stop the task too (a download or backup would run on)
                    self.api.nodes(self.node).tasks(upid).delete()
                except Exception:  # noqa: BLE001
                    pass
                from ..events import Cancelled

                raise Cancelled("Cancelled by user")
            time.sleep(3)
        raise TimeoutError("Proxmox task timed out")

    def close(self) -> None:
        if self._ssh:
            self._ssh.close()


def parse_import_output(out: str) -> str | None:
    """Volume id from `qm disk import` output, for every known wording:
    PVE 7/8: "Successfully imported disk as 'unused0:NAS2:128/vm-128-disk-0.qcow2'"
    PVE 9:   "unused0: successfully imported disk 'NAS2:128/vm-128-disk-0.qcow2'"
    """
    for pat in (r"imported disk (?:as )?'(?:unused\d+:)?([^':]+:[^']+)'", r"'unused\d+:([^']+)'"):
        m = re.findall(pat, out, re.I)
        if m:
            return m[-1]
    return None

