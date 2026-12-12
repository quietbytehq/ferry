"""VMware ESX 3.x / 4.x (classic, with service console) over SSH. No vSphere API needed.

Very old hosts (VirtualCenter 2.x era) can't be reached by modern vSphere
libraries, and their SSH servers only speak algorithms that current SSH
libraries have removed. Ferry therefore drives the system OpenSSH client with
those legacy algorithms re-enabled for this connection only, reads the .vmx
and .vmdk descriptor files directly, and streams the flat disk files with
`cat`.

Requirements on the ESX host: SSH enabled and root login allowed
(/etc/ssh/sshd_config: PermitRootLogin yes, then `service sshd restart`).
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
import subprocess
import tempfile
import time
from contextlib import contextmanager

from ..config import Endpoint
from ..models import Disk, Firmware, Nic, OSFamily, VMSpec
from .base import Connector, StoragePool

LEGACY_OPTS = [
    "-o", "KexAlgorithms=+diffie-hellman-group1-sha1,diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1",
    "-o", "HostKeyAlgorithms=+ssh-rsa",
    "-o", "PubkeyAcceptedAlgorithms=+ssh-rsa",
    "-o", "Ciphers=+aes128-cbc,aes256-cbc,3des-cbc",
    "-o", "ConnectTimeout=20",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=6",
    "-o", "StrictHostKeyChecking=yes",       # only keys the user approved (audit H2); new ones are asked about first
    "-o", "LogLevel=ERROR",
]

from ..paths import WINDOWS, known_hosts, popen_kwargs, ssh_binary

KNOWN_HOSTS = known_hosts()

# One round trip returns everything Ferry needs about every registered VM.
INVENTORY_SCRIPT = r'''
list_vms() {
  if command -v vmware-cmd >/dev/null 2>&1; then vmware-cmd -l 2>/dev/null
  elif command -v vim-cmd >/dev/null 2>&1; then
    vim-cmd vmsvc/getallvms 2>/dev/null | sed -n 's/^[0-9][0-9]* .*\[\(.*\)\] \(.*\.vmx\).*/\/vmfs\/volumes\/\1\/\2/p'
  else find /vmfs/volumes/ -maxdepth 3 -name '*.vmx' 2>/dev/null; fi
}
fsize() { ls -lL "$1" 2>/dev/null | awk '{print $5}'; }
list_vms | while read -r v; do
  [ -f "$v" ] || continue
  d=$(dirname "$v")
  echo "@@VM $v"
  st=""
  if command -v vmware-cmd >/dev/null 2>&1; then st=$(vmware-cmd "$v" getstate 2>/dev/null | sed 's/.*= *//'); fi
  echo "@@STATE $st"
  echo "@@VMX"; cat "$v"
  echo "@@FILES"
  for f in "$d"/*; do echo "$(fsize "$f") $(basename "$f")"; done
  for f in "$d"/*.vmdk; do
    case "$f" in *-flat.vmdk|*-delta.vmdk|*-rdm.vmdk|*-rdmp.vmdk|*-ctk.vmdk) continue;; esac
    s=$(fsize "$f"); [ -n "$s" ] && [ "$s" -lt 100000 ] || continue
    echo "@@DESC $(basename "$f")"; cat "$f"
  done
  vmsd="${v%.vmx}.vmsd"
  if [ -f "$vmsd" ]; then echo "@@VMSD"; cat "$vmsd"; fi
  echo "@@END"
done
'''

STORAGE_SCRIPT = r'''
if command -v vdf >/dev/null 2>&1; then vdf -P 2>/dev/null; else df -P 2>/dev/null; fi
'''


def parse_kv(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip().lower()] = v.strip().strip('"')
    return out


EXTENT_RE = re.compile(r'^(RW|RDONLY|NOACCESS)\s+(\d+)\s+(\w+)\s+"([^"]+)"', re.I)


def parse_descriptor(text: str) -> tuple[str, list[tuple[int, str, str]]]:
    """Return (createType, [(sectors, extent_type, file)])."""
    create = ""
    extents = []
    for line in text.splitlines():
        line = line.strip()
        m = EXTENT_RE.match(line)
        if m:
            extents.append((int(m.group(2)), m.group(3).upper(), m.group(4)))
        elif line.lower().startswith("createtype"):
            create = line.split("=", 1)[1].strip().strip('"')
    return create, extents


def esx_os_family(guest: str) -> OSFamily:
    g = (guest or "").lower()
    if g.startswith("win"):
        return OSFamily.WINDOWS
    if any(k in g for k in ("linux", "rhel", "sles", "suse", "ubuntu", "debian", "centos", "redhat", "mandrake", "turbolinux", "oracle", "other24x", "other26x")):
        return OSFamily.LINUX
    return OSFamily.OTHER


def parse_inventory(text: str) -> list[VMSpec]:
    vms: list[VMSpec] = []
    for block in text.split("@@VM ")[1:]:
        lines = block.split("\n")
        vmx_path = lines[0].strip()
        sections: dict[str, list[str]] = {}
        cur = None
        descs: dict[str, str] = {}
        state = ""
        for line in lines[1:]:
            if line.startswith("@@STATE"):
                state = line[7:].strip()
                cur = None
            elif line.startswith("@@DESC "):
                cur = "DESC:" + line[7:].strip()
                sections[cur] = []
            elif line.startswith("@@"):
                cur = line[2:].strip()
                sections[cur] = []
            elif cur:
                sections[cur].append(line)
        for k, v in sections.items():
            if k.startswith("DESC:"):
                descs[k[5:]] = "\n".join(v)
        vmx = parse_kv("\n".join(sections.get("VMX", [])))
        files = {}
        for line in sections.get("FILES", []):
            parts = line.strip().split(" ", 1)
            if len(parts) == 2 and parts[0].isdigit():
                files[parts[1]] = int(parts[0])
        vmsd = parse_kv("\n".join(sections.get("VMSD", [])))
        vms.append(_spec_from(vmx_path, vmx, files, descs, vmsd, state))
    return vms


def _spec_from(vmx_path, vmx, files, descs, vmsd, state) -> VMSpec:
    d = posixpath.dirname(vmx_path)
    warnings: list[str] = []
    disks: list[Disk] = []
    has_snap = int(vmsd.get("snapshot.numsnapshots", "0") or 0) > 0
    dev_re = re.compile(r"^(scsi|ide|sata|nvme)(\d+):(\d+)\.filename$")
    for key in sorted(vmx):
        m = dev_re.match(key)
        if not m:
            continue
        bus, ctrl, unit = m.group(1), m.group(2), m.group(3)
        prefix = f"{bus}{ctrl}:{unit}"
        if vmx.get(f"{prefix}.present", "true").lower() != "true":
            continue
        dtype = vmx.get(f"{prefix}.devicetype", "").lower()
        fname = vmx[key]
        if "cdrom" in dtype or "floppy" in dtype or not fname.lower().endswith(".vmdk"):
            continue
        rel = fname if fname.startswith("/") else posixpath.join(d, fname)
        base = posixpath.basename(rel)
        label = f"{bus.upper()} {ctrl}:{unit}"
        if re.search(r"-\d{6}\.vmdk$", base):
            has_snap = True
            warnings.append(f"{label}: runs on a snapshot delta ({base}); delete/consolidate snapshots first")
        desc = descs.get(base) if posixpath.dirname(rel) == d else None
        if desc is None:
            warnings.append(f"{label}: descriptor {base} not readable (disk outside the VM folder or monolithic)")
            disks.append(Disk(label, 0, None, rel, controller=bus, extra={"extents": []}))
            continue
        create, extents = parse_descriptor(desc)
        if create.lower() not in ("vmfs", "monolithicflat", "twogbmaxextentflat", "vmfsthin", "vmfspreallocated", "vmfseagerzeroedthick"):
            warnings.append(f"{label}: disk type '{create}' is not supported yet (only flat VMFS disks)")
        ext_paths = [posixpath.normpath(e[2] if e[2].startswith("/") else posixpath.join(d, e[2])) for e in extents]
        home = posixpath.normpath(posixpath.dirname(rel))
        outside = [p for p in ext_paths if posixpath.dirname(p) != home]
        if outside:
            # extents always sit beside their descriptor; anything else would copy another VM's or the host's files
            warnings.append(f"{label}: the disk descriptor points outside its own folder "
                            f"({posixpath.basename(outside[0])}); Ferry won't copy it")
            disks.append(Disk(label, 0, None, rel, controller=bus, extra={"extents": []}))
            continue
        if any(e[1] not in ("VMFS", "FLAT") for e in extents):
            warnings.append(f"{label}: extent type {', '.join(sorted({e[1] for e in extents}))} not supported (RDM/sparse)")
        cap = sum(e[0] for e in extents) * 512
        used = sum(files.get(posixpath.basename(p), 0) for p in ext_paths) or None
        disks.append(Disk(label, cap, used, rel, thin=create.lower() == "vmfsthin", controller=bus,
                          extra={"extents": ext_paths, "createType": create}))

    nics = []
    for key in sorted(vmx):
        m = re.match(r"^ethernet(\d+)\.present$", key)
        if not m or vmx[key].lower() != "true":
            continue
        n = m.group(1)
        mac = vmx.get(f"ethernet{n}.generatedaddress") or vmx.get(f"ethernet{n}.address", "")
        nics.append(Nic(f"Network adapter {int(n) + 1}", mac, vmx.get(f"ethernet{n}.networkname", ""),
                        vmx.get(f"ethernet{n}.virtualdev", "vlance")))

    guest = vmx.get("guestos", "")
    st = state.lower()
    power = "on" if st == "on" else "off" if st == "off" else ("suspended" if "susp" in st else (st or "unknown"))
    if power == "unknown":
        warnings.append("Could not read the power state (vmware-cmd missing); make sure the VM is off")
    cpus = int(vmx.get("numvcpus", "1") or 1)
    return VMSpec(
        name=vmx.get("displayname") or posixpath.basename(vmx_path)[:-4],
        platform="esxssh",
        cpus=cpus,
        cores_per_socket=int(vmx.get("cpuid.corespersocket", cpus) or cpus),
        memory_mb=int(vmx.get("memsize", "256") or 256),
        firmware=Firmware.UEFI if vmx.get("firmware", "bios").lower() == "efi" else Firmware.BIOS,
        os_family=esx_os_family(guest),
        guest_id=guest,
        power_state=power,
        has_snapshots=has_snap,
        disks=disks,
        nics=nics,
        warnings=warnings,
    )


def _write_askpass(folder: str) -> str:
    from ..sshhelper import write_askpass

    return write_askpass(folder)


def scan_host_key(host: str, port: int, timeout: float = 40) -> tuple[str, str]:
    """(key type, base64 key) the host offers, fetched with the same ssh client and algorithms Ferry uses, and with
    every login method switched off: nothing about the user is sent. The key lands in a throwaway file only."""
    folder = tempfile.mkdtemp(prefix="ferry-scan-")
    scratch = os.path.join(folder, "known_hosts")
    try:
        pairs = zip(LEGACY_OPTS[::2], LEGACY_OPTS[1::2])
        opts = [x for flag, val in pairs if not val.startswith("StrictHostKeyChecking=") for x in (flag, val)]
        args = [ssh_binary(), *opts, "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={scratch}",
                "-o", "GlobalKnownHostsFile=" + ("NUL" if WINDOWS else "/dev/null"), "-o", "HashKnownHosts=no",
                "-o", "BatchMode=yes", "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
                "-o", "PubkeyAuthentication=no", "-o", "GSSAPIAuthentication=no", "-p", str(port),
                "--", f"ferry-scan@{host}", "true"]
        subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, **popen_kwargs())
        for line in (open(scratch).read().splitlines() if os.path.exists(scratch) else []):
            parts = line.split()
            if len(parts) >= 3:
                return parts[1], parts[2]
    finally:
        import shutil

        shutil.rmtree(folder, ignore_errors=True)
    raise RuntimeError(f"ssh {host}: could not read the host's SSH key (is SSH on port {port} reachable?)")


def check_host_key(host: str, port: int) -> None:
    """Raise TrustError unless the key this host offers is one the user approved in Ferry's known_hosts."""
    import base64
    import hashlib

    from ..trust import TrustError, ssh_host_entry

    ktype, kb64 = scan_host_key(host, port)
    entry = ssh_host_entry(host, port)
    saved = []
    if KNOWN_HOSTS.exists():
        for line in KNOWN_HOSTS.read_text().splitlines():
            p = line.split()
            if len(p) >= 3 and entry in p[0].split(","):
                saved.append((p[1], p[2]))
    if (ktype, kb64) in saved:
        return
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(kb64)).digest()).decode().rstrip("=")
    old = next((b for t, b in saved if t == ktype), None)
    oldfp = ("SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(old)).digest()).decode().rstrip("=")
             if old else None)
    raise TrustError("ssh", host, port, fp, changed=bool(old), old=oldfp, data={"key_type": ktype, "key_b64": kb64})


class ESXSSHConnector(Connector):
    platform = "esxssh"

    def __init__(self, ep: Endpoint):
        self.ep = ep
        # the host key is checked (and, if new, asked about) before any password or key is offered
        check_host_key(ep.host, ep.port or ep.ssh_port or 22)
        self._pw = None if ep.ssh_key else ep.password()
        self._askpass_dir = tempfile.mkdtemp(prefix="ferry-")
        self._askpass = _write_askpass(self._askpass_dir)
        KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
        out = self.run("vmware -v 2>/dev/null || cat /etc/vmware-release 2>/dev/null || uname -r", timeout=40)
        self.version = out.strip().splitlines()[0] if out.strip() else "ESX (unknown version)"
        self._cache: dict[str, VMSpec] = {}

    # ---- ssh plumbing --------------------------------------------------------------
    def _cmd(self, remote: str) -> list[str]:
        user = self.ep.user or "root"
        args = [ssh_binary(), *LEGACY_OPTS, "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-p", str(self.ep.port or self.ep.ssh_port or 22)]
        if self.ep.ssh_key:
            args += ["-i", os.path.expanduser(self.ep.ssh_key), "-o", "BatchMode=yes"]
        else:
            args += ["-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "NumberOfPasswordPrompts=1",
                     "-o", "PubkeyAuthentication=no"]
        return args + ["--", f"{user}@{self.ep.host}", remote]

    def _env(self) -> dict:
        env = dict(os.environ)
        if self._pw is not None:
            env.update(SSH_ASKPASS=self._askpass, SSH_ASKPASS_REQUIRE="force", FERRY_SSH_PW=self._pw, FERRY_ASKPASS="1")
            if not WINDOWS:
                env.setdefault("DISPLAY", ":0")
        return env

    def run(self, remote: str, timeout: float | None = 300, check: bool = True) -> str:
        p = subprocess.run(self._cmd(remote), env=self._env(), stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout, **popen_kwargs())
        out, err = p.stdout.decode(errors="replace"), p.stderr.decode(errors="replace")
        if check and p.returncode != 0:
            msg = err.strip() or out.strip()
            if "Permission denied" in msg:
                msg += " — check the password, and that root SSH login is allowed on the ESX host (PermitRootLogin yes)"
            if "no matching" in msg.lower() or "unable to negotiate" in msg.lower():
                msg += " — the host's SSH algorithms are not supported by this system's ssh client"
            raise RuntimeError(f"ssh {self.ep.host}: {msg[:600]}")
        return out

    @contextmanager
    def open_stream(self, disk: Disk):
        """Yield a binary file object streaming the disk's flat extents in order."""
        exts = disk.extra.get("extents") or []
        if not exts:
            raise RuntimeError(f"{disk.label}: no readable extents")
        p = subprocess.Popen(self._cmd("cat " + " ".join(shlex.quote(e) for e in exts)), env=self._env(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             bufsize=0, **popen_kwargs())
        try:
            yield p.stdout
            code = p.wait(timeout=60)
            if code != 0:
                raise RuntimeError(f"reading {disk.label} failed: {p.stderr.read().decode(errors='replace')[:400]}")
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()

    # ---- inventory -------------------------------------------------------------------
    def list_vms(self) -> list[VMSpec]:
        text = self.run(INVENTORY_SCRIPT, timeout=300)
        vms = parse_inventory(text)
        self._cache = {v.name: v for v in vms}
        self._paths = {}
        for block, vm in zip(text.split("@@VM ")[1:], vms, strict=True):
            self._paths[vm.name] = block.split("\n", 1)[0].strip()
        self._cached_at = time.time()
        return vms

    def get_vm(self, name: str, max_age: float = 0) -> VMSpec:
        """Fresh by default (power state matters); pass max_age to reuse a recent inventory read."""
        if not (max_age and self._cache and time.time() - getattr(self, "_cached_at", 0) < max_age):
            self.list_vms()
        if name in self._cache:
            return self._cache[name]
        raise LookupError(f"VM '{name}' not found on {self.ep.name}")

    def storage(self) -> list[StoragePool]:
        pools = []
        for line in self.run(STORAGE_SCRIPT, timeout=60).splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 6 and parts[1].isdigit():
                mount = parts[-1]
                if mount.startswith("/vmfs/volumes") or mount == "/":
                    pools.append(StoragePool(mount, int(parts[1]) * 1024, int(parts[3]) * 1024,
                                             "vmfs" if mount.startswith("/vmfs") else "local"))
        return pools

    def _vmx_path(self, name: str) -> str:
        if name in getattr(self, "_paths", {}):
            return self._paths[name]
        out = self.run(INVENTORY_SCRIPT, timeout=300)
        for block in out.split("@@VM ")[1:]:
            path = block.split("\n", 1)[0].strip()
            vmx = parse_kv(block.split("@@VMX", 1)[1].split("@@FILES", 1)[0]) if "@@VMX" in block else {}
            if (vmx.get("displayname") or posixpath.basename(path)[:-4]) == name:
                return path
        raise LookupError(name)

    def shutdown(self, name: str, timeout: int = 600) -> None:
        vmx = shlex.quote(self._vmx_path(name))
        self.run(f"vmware-cmd {vmx} stop soft", timeout=120, check=False)
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.run(f"vmware-cmd {vmx} getstate", timeout=60, check=False)
            if st.strip().endswith("off"):
                return
            time.sleep(10)
        raise TimeoutError(f"{name} did not power off within {timeout}s")

    def md5_on_host(self, disk: Disk) -> str:
        exts = disk.extra.get("extents") or []
        out = self.run("cat " + " ".join(shlex.quote(e) for e in exts) + " | md5sum", timeout=None)
        return out.split()[0]

    def close(self) -> None:
        import shutil

        shutil.rmtree(self._askpass_dir, ignore_errors=True)
