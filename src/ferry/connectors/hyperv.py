"""Hyper-V connector over WinRM (PowerShell remoting).

Phase 1: inventory and storage checks, so `ferry inventory` and `ferry plan`
already work against Hyper-V hosts. Migration to/from Hyper-V is phase 2.
"""

from __future__ import annotations

import json

import winrm

from ..config import Endpoint
from ..models import Disk, Firmware, Nic, OSFamily, VMSpec
from .base import Connector, StoragePool


class HyperVConnector(Connector):
    platform = "hyperv"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        scheme = "https" if (ep.port or 5985) == 5986 else "http"
        self.session = winrm.Session(
            f"{scheme}://{ep.host}:{ep.port or 5985}/wsman",
            auth=(ep.user, ep.password()),
            transport=ep.transport,
            server_cert_validation="validate" if ep.verify_ssl else "ignore",
        )
        self.version = self.ps("(Get-CimInstance Win32_OperatingSystem).Caption").strip()

    def ps(self, script: str) -> str:
        r = self.session.run_ps(script)
        if r.status_code != 0:
            raise RuntimeError(r.std_err.decode(errors="replace")[:800])
        return r.std_out.decode(errors="replace")

    def ps_json(self, script: str):
        out = self.ps(f"{script} | ConvertTo-Json -Depth 5 -Compress").strip()
        if not out:
            return []
        data = json.loads(out)
        return data if isinstance(data, list) else [data]

    _VM_SCRIPT = r"""
Get-VM {filter} | ForEach-Object {{
  $vm = $_
  [pscustomobject]@{{
    Name = $vm.Name
    State = [string]$vm.State
    Generation = $vm.Generation
    Cpus = $vm.ProcessorCount
    MemoryMB = [int]($vm.MemoryStartup / 1MB)
    Snapshots = @(Get-VMSnapshot -VM $vm).Count
    Disks = @(Get-VMHardDiskDrive -VM $vm | ForEach-Object {{
      $v = Get-VHD -Path $_.Path
      [pscustomobject]@{{ Path=$_.Path; Ctrl=[string]$_.ControllerType; Size=$v.Size; Used=$v.FileSize; Type=[string]$v.VhdType; Parent=$v.ParentPath }}
    }})
    Nics = @(Get-VMNetworkAdapter -VM $vm | ForEach-Object {{
      [pscustomobject]@{{ Name=$_.Name; Mac=$_.MacAddress; Switch=$_.SwitchName }}
    }})
  }}
}}"""

    def _to_spec(self, d: dict) -> VMSpec:
        warnings = []
        disks = []
        for x in d.get("Disks") or []:
            if x.get("Parent"):
                warnings.append(f"{x['Path']}: differencing disk (checkpoint); merge checkpoints first")
            disks.append(Disk(x["Path"], int(x["Size"]), int(x["Used"]), x["Path"], thin=x.get("Type") == "Dynamic", controller=x.get("Ctrl", "").lower()))
        nics = [Nic(n["Name"], n["Mac"], n.get("Switch") or "") for n in d.get("Nics") or []]
        state = (d.get("State") or "").lower()
        return VMSpec(
            name=d["Name"],
            platform="hyperv",
            cpus=int(d["Cpus"]),
            cores_per_socket=int(d["Cpus"]),
            memory_mb=int(d["MemoryMB"]),
            firmware=Firmware.UEFI if int(d["Generation"]) == 2 else Firmware.BIOS,
            os_family=OSFamily.OTHER,
            guest_id=f"gen{d['Generation']}",
            power_state="off" if state == "off" else ("on" if state == "running" else state),
            has_snapshots=int(d.get("Snapshots") or 0) > 0,
            disks=disks,
            nics=nics,
            warnings=warnings,
        )

    def list_vms(self) -> list[VMSpec]:
        return [self._to_spec(d) for d in self.ps_json(self._VM_SCRIPT.format(filter=""))]

    def get_vm(self, name: str) -> VMSpec:
        safe = name.replace("'", "''")
        data = self.ps_json(self._VM_SCRIPT.format(filter=f"-Name '{safe}'"))
        if not data:
            raise LookupError(f"VM '{name}' not found on {self.ep.name}")
        return self._to_spec(data[0])

    def storage(self) -> list[StoragePool]:
        vols = self.ps_json(
            "Get-Volume | Where-Object { $_.DriveLetter -or $_.FileSystemLabel } | "
            "Select-Object DriveLetter, FileSystemLabel, FileSystem, Size, SizeRemaining"
        )
        csvs = []
        try:
            csvs = self.ps_json(
                "Get-ClusterSharedVolume -ErrorAction Stop | ForEach-Object { [pscustomobject]@{ "
                "Name=$_.SharedVolumeInfo.FriendlyVolumeName; Size=$_.SharedVolumeInfo.Partition.Size; "
                "Free=$_.SharedVolumeInfo.Partition.FreeSpace } }"
            )
        except RuntimeError:
            pass
        pools = [
            StoragePool(f"{v['DriveLetter']}:" if v.get("DriveLetter") else v.get("FileSystemLabel", "?"),
                        int(v.get("Size") or 0), int(v.get("SizeRemaining") or 0), (v.get("FileSystem") or "").lower())
            for v in vols
        ]
        pools += [StoragePool(c["Name"], int(c["Size"]), int(c["Free"]), "csv", True) for c in csvs]
        return pools
