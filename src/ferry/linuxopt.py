"""Linux guests on the Optimize page: proof, read through the guest agent, that Linux can boot from VirtIO.

Linux has the VirtIO drivers in its kernel, but the disk driver must also be inside the start-up image (initramfs),
or Linux can't find its root disk after the switch. Distributions that build a host-only image (RHEL, CentOS,
Rocky, SUSE) leave it out when the system was installed on another disk type. Everything here is read-only.
"""

from __future__ import annotations

import re

PROBE_SH = r"""
k=$(uname -r)
has() {
  if grep -q "/$1\.ko" "/lib/modules/$k/modules.builtin" 2>/dev/null; then echo builtin; return; fi
  for f in "/boot/initramfs-$k.img" "/boot/initrd.img-$k" "/boot/initrd-$k"; do
    [ -r "$f" ] || continue
    if command -v lsinitrd >/dev/null 2>&1; then l=$(lsinitrd "$f" 2>/dev/null)
    elif command -v lsinitramfs >/dev/null 2>&1; then l=$(lsinitramfs "$f" 2>/dev/null)
    else echo unknown; return; fi
    case "$l" in *"/$1.ko"*) echo initramfs; return;; esac
    echo missing; return
  done
  echo unknown
}
mod() {
  if grep -q "/$1\.ko" "/lib/modules/$k/modules.builtin" 2>/dev/null || modinfo "$1" >/dev/null 2>&1; then echo yes; else echo no; fi
}
tab=$(grep -Ec '^[[:space:]]*/dev/(hd[a-z]|disk/by-id/ata-|disk/by-path/)' /etc/fstab 2>/dev/null)
echo "FERRYLNX kernel=$k scsi=$(has virtio_scsi) net=$(mod virtio_net) fstab=${tab:-0}"
"""

FIX_INITRAMFS = ("Inside the VM, as root: on RHEL, CentOS, Rocky, Alma, Fedora or SUSE run "
                 "dracut -f --add-drivers \"virtio_scsi virtio_blk virtio_pci\"   On Debian or Ubuntu add a line "
                 "virtio_scsi to /etc/initramfs-tools/modules and run update-initramfs -u   Then click Check again")


def probe_command() -> list[str]:
    return ["/bin/sh", "-c", PROBE_SH]


def parse_probe(out: str, disks: bool = True, nics: bool = True) -> tuple[bool, str]:
    """(ready, one plain sentence). Only what the chosen changes need is required."""
    m = re.search(r"FERRYLNX kernel=(\S+) scsi=(\w+) net=(\w+) fstab=(\d+)", out or "")
    if not m:
        raise RuntimeError("no answer from the check inside Linux")
    kernel, scsi, net, fstab = m.group(1), m.group(2), m.group(3), int(m.group(4))
    if disks and int(fstab):
        return False, ("/etc/fstab names a disk by its old position (/dev/hd…, by-id/ata-… or by-path): after the "
                       "switch that name is gone. Change those lines to UUID=… (see blkid), then click Check again")
    if disks and scsi == "missing":
        return False, (f"The start-up image of kernel {kernel} has no VirtIO SCSI driver, so Linux could not find its "
                       "disk after the switch. " + FIX_INITRAMFS)
    if disks and scsi not in ("builtin", "initramfs"):
        return False, (f"Ferry couldn't read the start-up image of kernel {kernel} (it isn't in /boot under its usual "
                       "name, or the VM has no lsinitrd / lsinitramfs), so it can't prove that Linux would boot from "
                       "a VirtIO disk. " + FIX_INITRAMFS)
    if nics and net != "yes":
        return False, f"Kernel {kernel} has no virtio_net driver, so the network card can't switch"
    bits = ([f"virtio_scsi ({'built in' if scsi == 'builtin' else 'in the start-up image'})"] if disks else []) + \
           (["virtio_net"] if nics else [])
    return True, f"kernel {kernel}: {' and '.join(bits) or 'nothing to check'} present"


def refused(e) -> str:
    return ("The guest agent answers but won't run Ferry's read-only check (" + str(e)[:120] + "). On RHEL and its "
            "relatives guest-exec is blocked by default: allow guest-exec and guest-exec-status in "
            "/etc/sysconfig/qemu-ga, restart qemu-guest-agent, then click Check again")


def drivers_ready(dst, vmid: int, disks: bool = True, nics: bool = True) -> tuple[bool, str]:
    """Ask the guest agent. An agent that refuses to run commands is 'no proof', never 'ready'."""
    try:
        out = dst.agent_exec(vmid, probe_command(), timeout=120)
    except Exception as e:  # noqa: BLE001
        return False, refused(e)
    return parse_probe(out, disks, nics)
