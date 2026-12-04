"""Inventory and readiness report for a source's VMs (the planning sheet for a migration)."""

from __future__ import annotations

import re

from .models import VMSpec

OLD_GUEST = re.compile(r"win(2000|xp|net|longhorn|vista)|winNT|win9|win3|dos|rhel[2-5]|sles(9|10)\b|centos[45]|netware|os2", re.I)
HEADERS = ["VM", "State", "Guest OS", "vCPU", "Memory (GiB)", "Firmware", "Disks", "Provisioned (GiB)", "Used (GiB)",
           "Snapshots", "Readiness", "What to do first", "Est. copy time (h)", "Wave"]
WIDTHS = [34, 10, 26, 7, 13, 10, 7, 17, 12, 11, 16, 60, 17, 8]


def readiness(vm: VMSpec) -> tuple[str, list[str]]:
    todo = []
    if not vm.disks:
        return "Not ready", ["no disks found"]
    if vm.has_snapshots:
        todo.append("delete (consolidate) snapshots")
    if vm.power_state == "on":
        todo.append("shut down, or let Ferry shut it down")
    if OLD_GUEST.search(vm.guest_id or ""):
        todo.append("old OS: migrates on IDE + e1000; set the IP again afterwards")
    todo += [w for w in vm.warnings if w]
    blocked = vm.has_snapshots
    return ("Not ready" if blocked else ("Ready after shutdown" if vm.power_state == "on" else "Ready")), todo


def rows(vms: list[VMSpec], mb_per_s: float = 80.0) -> list[list]:
    """Header + one row per VM + a totals row. Copy time assumes `mb_per_s` over the provisioned size."""
    gib = 1024 ** 3
    out = [list(HEADERS)]
    tp = tu = th = 0.0
    for vm in sorted(vms, key=lambda v: v.name.lower()):
        state, todo = readiness(vm)
        prov, used = vm.total_provisioned / gib, vm.total_used / gib
        hours = vm.total_provisioned / (mb_per_s * 1e6) / 3600
        tp, tu, th = tp + prov, tu + used, th + hours
        out.append([vm.name, vm.power_state, vm.guest_id or vm.os_family.value, vm.cpus, round(vm.memory_mb / 1024, 1),
                    vm.firmware.value.upper(), len(vm.disks), round(prov, 1), round(used, 1),
                    "yes" if vm.has_snapshots else "no", state, "; ".join(todo), round(hours, 2), ""])
    out.append([f"Total: {len(vms)} VMs", "", "", "", "", "", "", round(tp, 1), round(tu, 1), "", "", f"copy time at {mb_per_s:.0f} MB/s", round(th, 1), ""])
    return out
