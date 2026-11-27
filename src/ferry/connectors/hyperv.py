"""Hyper-V connector: PowerShell over WinRM for control, SMB (admin shares) for disk data.

Requirements on the Hyper-V host:
  * PowerShell remoting: `Enable-PSRemoting -Force` (WinRM, TCP 5985)
  * File sharing reachable with the admin shares (C$, D$ ...) — default on Windows Server
  * The account is a local administrator
"""

from __future__ import annotations

import json
import ntpath

import winrm

from ..config import Endpoint
from ..models import Disk, Firmware, Nic, OSFamily, VMSpec
from .base import Connector, StoragePool


def ps_str(s: str) -> str:
    """Quote a value for PowerShell single-quoted strings."""
    return "'" + str(s).replace("'", "''") + "'"


class HyperVConnector(Connector):
    platform = "hyperv"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        self._pw = ep.password()
        scheme = "https" if (ep.port or 5985) == 5986 else "http"
        self.session = winrm.Session(
            f"{scheme}://{ep.host}:{ep.port or 5985}/wsman",
            auth=(ep.user, self._pw),
            transport=ep.transport,
            server_cert_validation="validate" if ep.verify_ssl else "ignore",
            operation_timeout_sec=60,
            read_timeout_sec=90,
        )
        self.version = self.ps("(Get-CimInstance Win32_OperatingSystem).Caption").strip()
        self._smb = False

    # ---- powershell ------------------------------------------------------------------
    def ps(self, script: str) -> str:
        r = self.session.run_ps("$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'\n" + script)
        if r.status_code != 0:
            err = r.std_err.decode(errors="replace")
            # strip CLIXML noise
            if "<Objs" in err:
                import re

                msgs = re.findall(r'<S S="Error">(.*?)</S>', err)
                err = " ".join(m.replace("_x000D__x000A_", " ") for m in msgs) or err
            raise RuntimeError(err.strip()[:800])
        return r.std_out.decode(errors="replace")

    def ps_json(self, script: str):
        out = self.ps(f"{script} | ConvertTo-Json -Depth 6 -Compress").strip()
        if not out:
            return []
        data = json.loads(out)
        return data if isinstance(data, list) else [data]

    # ---- smb -------------------------------------------------------------------------
    def _smb_session(self):
        import smbclient

        if not self._smb:
            smbclient.register_session(self.ep.host, username=self.ep.user, password=self._pw, connection_timeout=30)
            self._smb = True
        return smbclient

    def unc(self, local_path: str) -> str:
        """'D:\\Hyper-V\\vm\\x.vhdx' -> '\\\\host\\D$\\Hyper-V\\vm\\x.vhdx'"""
        drive, rest = ntpath.splitdrive(local_path)
        return f"\\\\{self.ep.host}\\{drive.rstrip(':')}${rest}"

    def smb_check(self, local_dir: str) -> None:
        smb = self._smb_session()
        smb.listdir(self.unc(ntpath.splitdrive(local_dir)[0] + "\\"))

    def makedirs(self, local_dir: str) -> None:
        self._smb_session().makedirs(self.unc(local_dir), exist_ok=True)

    def dir_has_files(self, local_dir: str) -> bool:
        smb = self._smb_session()
        try:
            return bool(smb.listdir(self.unc(local_dir)))
        except (FileNotFoundError, OSError):
            return False

    def open_write(self, local_path: str, mode: str = "wb"):
        return self._smb_session().open_file(self.unc(local_path), mode=mode, buffering=4 * 1024 * 1024)

    def remove_file(self, local_path: str) -> None:
        try:
            self._smb_session().remove(self.unc(local_path))
        except (FileNotFoundError, OSError):
            pass

    def remove_tree(self, local_dir: str) -> None:
        import smbclient.shutil

        self._smb_session()
        try:
            smbclient.shutil.rmtree(self.unc(local_dir))
        except (FileNotFoundError, OSError):
            pass

    # ---- inventory -------------------------------------------------------------------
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
            name=d["Name"], platform="hyperv", cpus=int(d["Cpus"]), cores_per_socket=int(d["Cpus"]),
            memory_mb=int(d["MemoryMB"]), firmware=Firmware.UEFI if int(d["Generation"]) == 2 else Firmware.BIOS,
            os_family=OSFamily.OTHER, guest_id=f"gen{d['Generation']}",
            power_state="off" if state == "off" else ("on" if state == "running" else state),
            has_snapshots=int(d.get("Snapshots") or 0) > 0, disks=disks, nics=nics,
            warnings=warnings + ["Hyper-V as a source arrives in a later version"],
        )

    def list_vms(self) -> list[VMSpec]:
        return [self._to_spec(d) for d in self.ps_json(self._VM_SCRIPT.format(filter=""))]

    def get_vm(self, name: str) -> VMSpec:
        data = self.ps_json(self._VM_SCRIPT.format(filter=f"-Name {ps_str(name)}"))
        if not data:
            raise LookupError(f"VM '{name}' not found on {self.ep.name}")
        return self._to_spec(data[0])

    def storage(self) -> list[StoragePool]:
        vols = self.ps_json(
            "Get-Volume | Where-Object { $_.DriveLetter -and $_.DriveType -eq 'Fixed' } | "
            "Select-Object DriveLetter, FileSystemLabel, FileSystem, Size, SizeRemaining"
        )
        return [StoragePool(f"{v['DriveLetter']}:", int(v.get("Size") or 0), int(v.get("SizeRemaining") or 0),
                            (v.get("FileSystem") or "").lower()) for v in vols]

    def host_info(self) -> dict:
        data = self.ps_json(r"""
$os = Get-CimInstance Win32_OperatingSystem
$cs = Get-CimInstance Win32_ComputerSystem
$h = Get-VMHost
[pscustomobject]@{
  LPs = $cs.NumberOfLogicalProcessors
  MemTotal = [int64]$cs.TotalPhysicalMemory
  MemFree = [int64]$os.FreePhysicalMemory * 1024
  Build = [int]$os.BuildNumber
  Caption = $os.Caption
  VhdPath = $h.VirtualHardDiskPath
  VmPath = $h.VirtualMachinePath
  Switches = @(Get-VMSwitch | Select-Object -ExpandProperty Name)
  VMs = @(Get-VM | Select-Object -ExpandProperty Name)
}""")
        return data[0]

    def bridges(self) -> list[str]:
        """Virtual switches (named 'bridges' so the GUI can treat both destinations alike)."""
        return sorted(self.host_info().get("Switches") or [])

    # ---- build ------------------------------------------------------------------------
    def vm_root(self, volume: str, name: str) -> str:
        """Folder for a migrated VM on the chosen volume, e.g. D:\\Hyper-V\\dc01."""
        info = self.host_info()
        default = info.get("VmPath") or ""
        base = default if default[:2].upper() == volume[:2].upper() else f"{volume[:2]}\\Hyper-V"
        return ntpath.join(base, name)

    def file_hash(self, local_path: str) -> str:
        return self.ps(f"(Get-FileHash -Algorithm SHA256 -LiteralPath {ps_str(local_path)}).Hash").strip().lower()

    def convert_to_vhdx(self, vhd: str, vhdx: str) -> None:
        self.ps(f"Convert-VHD -Path {ps_str(vhd)} -DestinationPath {ps_str(vhdx)} -VHDType Dynamic")

    def vhdx_content_hash(self, vhdx: str, size: int) -> str:
        """SHA-256 of the virtual disk's content, read through a read-only mount."""
        return self.ps(rf"""
$p = {ps_str(vhdx)}
$disk = Mount-VHD -Path $p -ReadOnly -NoDriveLetter -Passthru | Get-Disk
try {{
  $fs = New-Object System.IO.FileStream("\\.\PhysicalDrive$($disk.Number)", 'Open', 'Read', 'ReadWrite', 4194304)
  $sha = [System.Security.Cryptography.SHA256]::Create()
  $buf = New-Object byte[] 4194304
  [int64]$left = {int(size)}
  while ($left -gt 0) {{
    $want = [int][Math]::Min($buf.Length, $left)
    $n = $fs.Read($buf, 0, $want)
    if ($n -le 0) {{ break }}
    [void]$sha.TransformBlock($buf, 0, $n, $null, 0)
    $left -= $n
  }}
  [void]$sha.TransformFinalBlock($buf, 0, 0)
  $fs.Close()
  if ($left -ne 0) {{ throw "short read: $left bytes left" }}
  -join ($sha.Hash | ForEach-Object {{ $_.ToString('x2') }})
}} finally {{ Dismount-VHD -Path $p }}
""").strip().lower()

    def create_vm(self, name: str, root: str, gen: int, cpus: int, memory_mb: int, os_family: OSFamily) -> None:
        parent = ntpath.dirname(root)
        script = (
            f"New-VM -Name {ps_str(name)} -Generation {gen} -MemoryStartupBytes {int(memory_mb)}MB -Path {ps_str(parent)} -NoVHD | Out-Null\n"
            f"Set-VMMemory -VMName {ps_str(name)} -DynamicMemoryEnabled $false\n"
            f"Set-VMProcessor -VMName {ps_str(name)} -Count {int(cpus)}\n"
            f"Get-VMNetworkAdapter -VMName {ps_str(name)} | Remove-VMNetworkAdapter\n"
            f"Set-VM -Name {ps_str(name)} -Notes {ps_str('Migrated by Ferry')} -AutomaticCheckpointsEnabled $false -ErrorAction SilentlyContinue\n"
        )
        if gen == 2:
            if os_family == OSFamily.WINDOWS:
                script += f"Set-VMFirmware -VMName {ps_str(name)} -SecureBootTemplate MicrosoftWindows\n"
            else:
                script += f"Set-VMFirmware -VMName {ps_str(name)} -EnableSecureBoot Off\n"
        self.ps(script)

    def add_nic(self, name: str, switch: str, mac: str | None, legacy: bool) -> None:
        mac_arg = f" -StaticMacAddress {ps_str(mac.replace(':', '').upper())}" if mac else ""
        self.ps(f"Add-VMNetworkAdapter -VMName {ps_str(name)} -SwitchName {ps_str(switch)}"
                f"{' -IsLegacy $true' if legacy else ''}{mac_arg}")

    def attach_disk(self, name: str, path: str, controller: str, number: int, location: int) -> None:
        self.ps(f"Add-VMHardDiskDrive -VMName {ps_str(name)} -Path {ps_str(path)} -ControllerType {controller} "
                f"-ControllerNumber {number} -ControllerLocation {location}")

    def set_first_boot_disk(self, name: str) -> None:
        self.ps(f"$d = Get-VMHardDiskDrive -VMName {ps_str(name)} | Select-Object -First 1\n"
                f"Set-VMFirmware -VMName {ps_str(name)} -FirstBootDevice $d")

    def remove_vm(self, name: str) -> None:
        self.ps(f"$vm = Get-VM -Name {ps_str(name)} -ErrorAction SilentlyContinue\n"
                f"if ($vm) {{ if ($vm.State -ne 'Off') {{ Stop-VM -VM $vm -TurnOff -Force }}; Remove-VM -VM $vm -Force }}")

    def start(self, name: str) -> None:
        self.ps(f"Start-VM -Name {ps_str(name)}")

    def heartbeat(self, name: str) -> tuple[str, str]:
        d = self.ps_json(f"Get-VM -Name {ps_str(name)} | Select-Object @{{n='State';e={{[string]$_.State}}}}, @{{n='Heartbeat';e={{[string]$_.Heartbeat}}}}")[0]
        return d.get("State", ""), d.get("Heartbeat") or ""

    def close(self) -> None:
        if self._smb:
            try:
                import smbclient

                smbclient.delete_session(self.ep.host)
            except Exception:  # noqa: BLE001
                pass
