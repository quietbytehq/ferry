"""VMware ESXi / vCenter connector (source side).

Uses the vSphere SOAP API through pyvmomi. Old hosts (ESXi 5.x, 6.0) only
speak TLS 1.0/1.1 with old ciphers, which modern OpenSSL refuses; set
`legacy_tls = true` on the endpoint to relax that for this connection only.
"""

from __future__ import annotations

import ssl
from contextlib import contextmanager
from urllib.parse import quote

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim

from ..config import Endpoint
from ..trust import tune_ciphers
from ..models import Disk, Firmware, Nic, OSFamily, VMSpec
from .base import Connector, StoragePool


def ssl_context(verify: bool, legacy: bool) -> ssl.SSLContext:
    if verify and not legacy:
        ctx = ssl.create_default_context()
        tune_ciphers(ctx, False)
        return ctx
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    tune_ciphers(ctx, legacy)
    return ctx


def split_ds_path(path: str) -> tuple[str, str]:
    """'[datastore1] web01/web01.vmdk' -> ('datastore1', 'web01/web01.vmdk')"""
    if not path.startswith("["):
        raise ValueError(f"Not a datastore path: {path}")
    ds, rel = path[1:].split("]", 1)
    return ds, rel.strip()


def flat_name(vmdk_rel: str) -> str:
    """Descriptor 'web01/web01.vmdk' -> extent 'web01/web01-flat.vmdk' (VMFS/NFS flat disks)."""
    if not vmdk_rel.endswith(".vmdk"):
        raise ValueError(f"not a .vmdk path: {vmdk_rel}")
    return vmdk_rel[:-5] + "-flat.vmdk"


def os_family(guest_id: str) -> OSFamily:
    g = (guest_id or "").lower()
    if g.startswith("win"):
        return OSFamily.WINDOWS
    if any(k in g for k in ("linux", "ubuntu", "debian", "rhel", "centos", "sles", "suse", "oracle", "fedora", "rocky", "alma", "photon", "coreos")):
        return OSFamily.LINUX
    return OSFamily.OTHER


class VMwareConnector(Connector):
    platform = "vmware"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        self.spki = self.pin = None
        if not ep.verify_ssl or ep.legacy_tls:
            from ..trust import check_tls, hex_fingerprint

            # old hosts can't be verified the normal way: pin the certificate the user approved
            saved = check_tls(ep.host, ep.port or 443, legacy=ep.legacy_tls)
            self.spki, self.pin = saved.get("spki"), saved["fingerprint"]
        self.si = SmartConnect(
            host=ep.host,
            user=ep.user,
            pwd=ep.password(),
            port=ep.port or 443,
            sslContext=ssl_context(ep.verify_ssl, ep.legacy_tls),
            # pyVmomi compares this with the certificate of the login connection itself, before it sends the
            # password (audit H1)
            thumbprint=hex_fingerprint(self.pin) if self.pin else None,
        )
        self.content = self.si.RetrieveContent()
        about = self.content.about
        self.version = f"{about.name} {about.version} build {about.build}"
        self.is_vcenter = about.apiType == "VirtualCenter"

    # ---- inventory -------------------------------------------------------
    def _view(self, kind):
        view = self.content.viewManager.CreateContainerView(self.content.rootFolder, [kind], True)
        try:
            return list(view.view)
        finally:
            view.Destroy()

    def _find(self, name: str):
        for vm in self._view(vim.VirtualMachine):
            if vm.name == name:
                return vm
        raise LookupError(f"VM '{name}' not found on {self.ep.name}")

    def list_vms(self) -> list[VMSpec]:
        return [self._spec(vm) for vm in self._view(vim.VirtualMachine) if vm.config and not vm.config.template]

    def get_vm(self, name: str) -> VMSpec:
        return self._spec(self._find(name))

    def _datacenter_of(self, obj) -> str:
        while obj is not None and not isinstance(obj, vim.Datacenter):
            obj = obj.parent
        return obj.name if obj is not None else "ha-datacenter"

    def _spec(self, vm) -> VMSpec:
        cfg = vm.config
        hw = cfg.hardware
        dc = self._datacenter_of(vm)
        warnings: list[str] = []
        try:
            host_name = vm.runtime.host.name if vm.runtime.host else ""
        except Exception:  # noqa: BLE001  (no permission on the host object)
            host_name = ""

        # per-file usage from the VM's layout, to know real (thin) usage
        file_sizes: dict[str, int] = {}
        if vm.layoutEx and vm.layoutEx.file:
            for f in vm.layoutEx.file:
                file_sizes[f.name] = f.size

        controllers = {d.key: d for d in hw.device if isinstance(d, vim.vm.device.VirtualController)}
        disks: list[Disk] = []
        nics: list[Nic] = []
        for dev in hw.device:
            if isinstance(dev, vim.vm.device.VirtualDisk):
                b = dev.backing
                path = getattr(b, "fileName", "") or ""
                ctrl = controllers.get(dev.controllerKey)
                ctrl_kind = type(ctrl).__name__.replace("Virtual", "").replace("Controller", "").lower() if ctrl else ""
                if "scsi" in ctrl_kind or "logic" in ctrl_kind or "lsi" in ctrl_kind or "buslogic" in ctrl_kind:
                    ctrl_kind = "scsi"
                elif "ahci" in ctrl_kind or "sata" in ctrl_kind:
                    ctrl_kind = "sata"
                elif "nvme" in ctrl_kind:
                    ctrl_kind = "nvme"
                elif "ide" in ctrl_kind:
                    ctrl_kind = "ide"

                if not isinstance(b, vim.vm.device.VirtualDisk.FlatVer2BackingInfo):
                    warnings.append(f"{dev.deviceInfo.label}: backing {type(b).__name__} is not supported yet (only flat VMDKs; RDM/sparse/vSAN need manual handling)")
                if getattr(b, "parent", None) is not None:
                    warnings.append(f"{dev.deviceInfo.label}: disk is a snapshot delta; consolidate snapshots first")

                ds, rel = split_ds_path(path) if path.startswith("[") else ("", path)
                flat = flat_name(rel) if rel.endswith(".vmdk") else rel
                used = file_sizes.get(f"[{ds}] {flat}")
                disks.append(
                    Disk(
                        label=dev.deviceInfo.label,
                        capacity_bytes=int(dev.capacityInKB) * 1024,
                        used_bytes=used,
                        source_path=path,
                        thin=bool(getattr(b, "thinProvisioned", False)),
                        controller=ctrl_kind,
                        extra={"datastore": ds, "descriptor": rel, "flat": flat, "datacenter": dc,
                               "host": host_name},
                    )
                )
            elif isinstance(dev, vim.vm.device.VirtualEthernetCard):
                net = ""
                if hasattr(dev.backing, "deviceName"):
                    net = dev.backing.deviceName or ""
                elif hasattr(dev.backing, "port"):
                    net = f"dvportgroup:{dev.backing.port.portgroupKey}"
                nics.append(Nic(dev.deviceInfo.label, dev.macAddress, net, type(dev).__name__.replace("Virtual", "").lower()))

        if getattr(cfg, "keyId", None):
            warnings.append("VM is encrypted (VM Encryption); decrypt it before migration")

        state = {"poweredOff": "off", "poweredOn": "on", "suspended": "suspended"}.get(str(vm.runtime.powerState), str(vm.runtime.powerState))
        return VMSpec(
            name=vm.name,
            platform="vmware",
            cpus=hw.numCPU,
            cores_per_socket=getattr(hw, "numCoresPerSocket", 1) or 1,
            memory_mb=hw.memoryMB,
            firmware=Firmware.UEFI if (cfg.firmware or "bios") == "efi" else Firmware.BIOS,
            os_family=os_family(cfg.guestId),
            guest_id=cfg.guestId or "",
            power_state=state,
            has_snapshots=vm.snapshot is not None,
            disks=disks,
            nics=nics,
            warnings=warnings,
        )

    # ---- storage --------------------------------------------------------
    def storage(self) -> list[StoragePool]:
        pools = []
        for ds in self._view(vim.Datastore):
            s = ds.summary
            pools.append(StoragePool(s.name, int(s.capacity), int(s.freeSpace), s.type.lower(), bool(s.multipleHostAccess)))
        return pools

    # ---- transfer helpers ----------------------------------------------
    def disk_url(self, disk: Disk) -> str:
        """HTTPS URL of a disk's flat extent through the host/vCenter file service."""
        ds = disk.extra["datastore"]
        dc = disk.extra["datacenter"] if self.is_vcenter else "ha-datacenter"
        return (
            f"https://{self.ep.host}:{self.ep.port or 443}/folder/{quote(disk.extra['flat'])}"
            f"?dcPath={quote(dc)}&dsName={quote(ds)}"
        )

    def direct_read(self, disk: Disk) -> dict | None:
        """Read a disk straight from the ESXi host that holds it, instead of through vCenter's relay.

        vCenter issues a one-time ticket for the host's own file service (the same mechanism the vSphere
        datastore browser uses), so no ESXi password is needed. Returns the URL, the cookie that carries
        the ticket and the SHA-1 thumbprint vCenter reports for the host's certificate, or None when the
        connection is not a vCenter or the host is unknown.
        """
        host = disk.extra.get("host")
        if not self.is_vcenter or not host:
            return None
        url = (f"https://{host}/folder/{quote(disk.extra['flat'])}"
               f"?dcPath=ha-datacenter&dsName={quote(disk.extra['datastore'])}")
        spec = vim.SessionManager.HttpServiceRequestSpec(method="httpGet", url=url)
        t = self.content.sessionManager.AcquireGenericServiceTicket(spec=spec)
        return {"url": url, "host": host, "cookie": f"vmware_cgi_ticket={t.id}",
                "thumbprint": (t.sslThumbprint or "").upper()}

    @contextmanager
    def open_stream(self, disk: Disk):
        """Stream a disk's flat extent over HTTPS (used when Ferry relays the data itself)."""
        import requests
        from requests.adapters import HTTPAdapter

        class _TLS(HTTPAdapter):
            def __init__(self, ctx):
                self._ctx = ctx
                super().__init__()

            def init_poolmanager(self, *a, **kw):
                kw["ssl_context"] = self._ctx
                return super().init_poolmanager(*a, **kw)

        s = requests.Session()
        if self.pin:
            from ..trust import pinned_adapter

            s.mount("https://", pinned_adapter(self.pin, self.ep.legacy_tls))   # same certificate as the login
        else:
            s.mount("https://", _TLS(ssl_context(self.ep.verify_ssl, self.ep.legacy_tls)))
        r = s.get(self.disk_url(disk), auth=(self.ep.user, self.ep.password()), stream=True, timeout=(30, 300),
                  verify=self.ep.verify_ssl and not self.ep.legacy_tls)
        try:
            r.raise_for_status()
            r.raw.decode_content = False
            yield r.raw
        finally:
            r.close()
            s.close()

    def shutdown(self, name: str, timeout: int = 600) -> None:
        """Ask the guest OS to shut down (needs VMware Tools) and wait."""
        import time

        vm = self._find(name)
        if str(vm.runtime.powerState) == "poweredOff":
            return
        vm.ShutdownGuest()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if str(vm.runtime.powerState) == "poweredOff":
                return
            time.sleep(5)
        raise TimeoutError(f"{name} did not power off within {timeout}s")

    def close(self) -> None:
        try:
            Disconnect(self.si)
        except Exception:
            pass
