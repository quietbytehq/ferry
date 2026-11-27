"""Read-only health check of a Proxmox node. Reports; never changes anything."""

from __future__ import annotations

from .models import human
from .preflight import FAIL, OK, WARN, Check

PROBE = r"""
echo "kvm=$( [ -e /dev/kvm ] && echo yes || echo no )"
echo "gov=$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null)"
echo "swappiness=$(cat /proc/sys/vm/swappiness 2>/dev/null)"
echo "memtotal=$(awk '/MemTotal/ {print $2*1024}' /proc/meminfo)"
if [ -r /sys/module/zfs/parameters/zfs_arc_max ]; then
  echo "zfs=yes"
  echo "arcmax=$(cat /sys/module/zfs/parameters/zfs_arc_max)"
  echo "arcsize=$(awk '$1=="size" {print $3}' /proc/spl/kstat/zfs/arcstats 2>/dev/null)"
else echo "zfs=no"; fi
echo "updates=$(apt list --upgradable 2>/dev/null | grep -c upgradable)"
echo "pve=$(pveversion 2>/dev/null)"
echo "sockets=$(lscpu 2>/dev/null | awk -F: '/^Socket\(s\)/ {gsub(/ /,"",$2); print $2}')"
"""


def parse(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def checks(info: dict, node: str) -> list[Check]:
    res = []
    name = f"Host health ({node})"
    if info.get("kvm") != "yes":
        res.append(Check(f"{name}: virtualization", FAIL,
                         "/dev/kvm missing: enable VT-x/AMD-V in the server BIOS, or VMs cannot start"))
    else:
        res.append(Check(f"{name}: virtualization", OK, "VT-x/AMD-V enabled (KVM available)"))

    gov = info.get("gov", "")
    if gov and gov != "performance":
        res.append(Check(f"{name}: CPU governor", WARN,
                         f"'{gov}'. For best VM speed: apt install linux-cpupower && cpupower frequency-set -g performance "
                         "(add it to a systemd service or cron @reboot to keep it after a reboot)"))
    elif gov:
        res.append(Check(f"{name}: CPU governor", OK, "performance"))

    sw = info.get("swappiness", "")
    if sw.isdigit() and int(sw) > 10:
        res.append(Check(f"{name}: swappiness", WARN,
                         f"{sw}. Recommended 10: echo 'vm.swappiness=10' > /etc/sysctl.d/90-swappiness.conf && sysctl -w vm.swappiness=10"))
    elif sw.isdigit():
        res.append(Check(f"{name}: swappiness", OK, sw))

    if info.get("zfs") == "yes":
        mem = int(info.get("memtotal") or 0)
        arcmax = int(info.get("arcmax") or 0)
        size = int(info.get("arcsize") or 0)
        if arcmax == 0:
            cap = max(mem // 10, 2 * 1024**3) if mem else 0
            res.append(Check(f"{name}: ZFS ARC", WARN,
                             f"not capped (can use up to half the RAM, now {human(size)}). Cap it, e.g. ~{human(cap)}: "
                             f"echo 'options zfs zfs_arc_max={cap}' > /etc/modprobe.d/zfs.conf && "
                             f"echo {cap} > /sys/module/zfs/parameters/zfs_arc_max && update-initramfs -u"))
        else:
            res.append(Check(f"{name}: ZFS ARC", OK, f"capped at {human(arcmax)} (using {human(size)})"))

    up = info.get("updates", "")
    if up.isdigit() and int(up) > 0:
        pve = info.get("pve", "")
        res.append(Check(f"{name}: updates", WARN,
                         f"{up} package(s) can be updated: apt update && apt full-upgrade, or Updates in the web UI ({pve})"))
    elif up.isdigit():
        res.append(Check(f"{name}: updates", OK, f"up to date ({info.get('pve', '')})"))
    return res
