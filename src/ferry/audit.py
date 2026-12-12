"""Read-only performance audit of the VMs already on a Proxmox cluster.

Each VM gets one finding per setting (status + what it is now + what to do) and an overall verdict. Nothing here
changes a VM: `recommended_fixes` only names what the Optimize page could change, and in which form.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

OK, INFO, WARN, BAD = "ok", "info", "warn", "fail"
RANK = {OK: 0, INFO: 1, WARN: 2, BAD: 3}

# Proxmox ostype values
WINDOWS = {"wxp", "w2k", "w2k3", "w2k8", "wvista", "win7", "win8", "win10", "win11"}
# virtio-win's current drivers need Windows 10/11 or Server 2016+ (ostype win10 / win11); older stays as it is
LEGACY_WINDOWS = WINDOWS - {"win10", "win11"}
LINUX = {"l24", "l26"}

SLOW_CPUS = {"kvm64", "qemu64", "kvm32", "qemu32", "pentium", "486"}
EMULATED_NICS = {"e1000", "e1000e", "e1000-82540em", "e1000-82544gc", "e1000-82545em", "rtl8139", "vmxnet3", "i82551",
                 "i82557b", "i82559er", "ne2k_pci", "pcnet"}

# what the Optimize page can change (0.11.1); ticked by default or not
FIXES = {
    "disks": ("Move the disks to VirtIO SCSI single (IO thread, discard, SSD)", True),
    "nics": ("Network cards to VirtIO with multiqueue (same MAC address)", True),
    "agent": ("Turn on the QEMU guest agent", True),
    "tempdisk": ("Remove Ferry's temporary VirtIO disk", True),
    "cache": ("Disk cache 'unsafe' back to the safe default (none)", True),
    "discard": ("Turn on discard, so freed space goes back to thin storage", True),
    "cpu": ("CPU type x86-64-v2-AES", False),
    "sockets": ("One socket with the same number of cores", False),
    "numa": ("or: turn on NUMA and keep the sockets", False),
}


@dataclass
class Finding:
    setting: str
    status: str          # ok | info | warn | fail
    now: str
    advice: str = ""


@dataclass
class VMAudit:
    node: str
    vmid: int
    name: str
    state: str
    os: str              # "Windows", "Windows (legacy)", "Linux", "Other"
    ostype: str
    vcpus: int
    findings: list[Finding] = field(default_factory=list)
    fixes: list[str] = field(default_factory=list)
    verdict: str = ""
    tone: str = OK

    @property
    def worst(self) -> str:
        return max((f.status for f in self.findings), key=RANK.get, default=OK)

    def count(self, status: str) -> int:
        return sum(1 for f in self.findings if f.status == status)


def _opts(val: str) -> tuple[str, dict]:
    parts = str(val).split(",")
    kv = {}
    for p in parts[1:]:
        k, _, v = p.partition("=")
        kv[k] = v
    return parts[0], kv


def _size(kv: dict) -> str:
    return kv.get("size", "?")


def _file_format(vol: str) -> str:
    """'qcow2' / 'raw' / 'vmdk' from the volume's file name; '' for block volumes. The storage name is not part of
    the file name, so a storage called 'my.store' is not read as a format."""
    name = str(vol).partition(":")[2].rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1] if "." in name else ""
    return ext if ext in ("qcow2", "raw", "vmdk") else ""


def disks(cfg: dict) -> list[tuple[str, str, dict]]:
    """(slot, volume, options) of every real disk (no CD drives, no EFI/TPM state)."""
    out = []
    for k in sorted(cfg):
        if not re.fullmatch(r"(ide|sata|scsi|virtio)\d+", k):
            continue
        vol, kv = _opts(cfg[k])
        if kv.get("media") == "cdrom" or vol == "none":
            continue
        out.append((k, vol, kv))
    return out


def nics(cfg: dict) -> list[tuple[str, str, dict]]:
    out = []
    for k in sorted(cfg):
        if re.fullmatch(r"net\d+", k):
            first, kv = _opts(cfg[k])
            model = first.partition("=")[0]
            out.append((k, model, kv))
    return out


def topology(cfg: dict) -> tuple[int, int, int]:
    s, c = int(cfg.get("sockets", 1) or 1), int(cfg.get("cores", 1) or 1)
    return s, c, int(cfg.get("vcpus") or s * c)


def os_kind(ostype: str) -> str:
    if ostype in LEGACY_WINDOWS:
        return "Windows (legacy)"
    if ostype in WINDOWS:
        return "Windows"
    if ostype in LINUX:
        return "Linux"
    return "Other"


def audit_vm(node: str, vmid: int, state: str, cfg: dict, node_threads: int, mixed_cpus: bool = True) -> VMAudit:
    ostype = str(cfg.get("ostype", "") or "")
    kind = os_kind(ostype)
    win, legacy = kind.startswith("Windows"), kind == "Windows (legacy)"
    sockets, cores, vcpus = topology(cfg)
    a = VMAudit(node, int(vmid), str(cfg.get("name") or f"VM {vmid}"), state, kind, ostype, vcpus)
    F = a.findings.append
    ds = disks(cfg)
    if not ds:
        F(Finding("Disks", INFO, "no disks", "an empty VM: nothing to tune"))
        a.verdict, a.tone = "No disks", "muted"
        return a

    # ---- disks
    scsihw = str(cfg.get("scsihw", "lsi") or "lsi")
    for slot, vol, kv in ds:
        bus = re.match(r"[a-z]+", slot).group(0)
        where = f"{bus.upper()}, {_size(kv)}, {vol.split(':')[0]}" + (f" {_file_format(vol)}" if _file_format(vol) else "")
        if bus == "virtio":
            F(Finding(f"Disk {slot}", OK, where, "VirtIO block: fast"))
        elif bus == "scsi" and scsihw.startswith("virtio-scsi"):
            F(Finding(f"Disk {slot}", OK, f"{where}, {scsihw}", "VirtIO SCSI: fast"))
        elif legacy:
            F(Finding(f"Disk {slot}", INFO, where, "old Windows: no VirtIO drivers for it, so IDE/SATA is right"))
        elif bus == "ide":
            F(Finding(f"Disk {slot}", BAD, where, "IDE is the slowest disk type: one request at a time. Move to VirtIO SCSI"))
        elif bus == "sata":
            F(Finding(f"Disk {slot}", WARN, where, "emulated SATA: works without drivers, but VirtIO SCSI is much faster"))
        else:
            F(Finding(f"Disk {slot}", WARN, f"{where}, controller {scsihw}", "emulated SCSI controller: use VirtIO SCSI single"))
        cache = kv.get("cache", "")
        if cache == "unsafe":
            F(Finding(f"Disk {slot} cache", BAD, "unsafe", "a host crash can corrupt the disk: set cache to none"))
        elif cache in ("writeback", "writethrough", "directsync"):
            F(Finding(f"Disk {slot} cache", INFO, cache, "the Proxmox default 'none' is safer on shared storage; "
                                                        "writeback is faster but risks recent writes if the host crashes"))
        if win and not legacy and kv.get("discard") != "on":
            F(Finding(f"Disk {slot} discard", WARN, "off", "Windows can't hand freed space back to thin storage: turn on discard"))
        if vol.endswith(".qcow2"):
            F(Finding(f"Disk {slot} format", INFO, "qcow2", "snapshots work; raw is faster for small random writes, "
                                                           "above all on ZFS (change it with Move disk)"))
        if bus == "scsi" and scsihw == "virtio-scsi-single" and kv.get("iothread") != "1":
            F(Finding(f"Disk {slot} IO thread", INFO, "off", "turn on iothread so the disk gets its own thread"))

    # ---- network
    for slot, model, kv in nics(cfg):
        if model == "virtio":
            q = int(kv.get("queues", 0) or 0)
            if vcpus > 1 and q < 2 and win:
                F(Finding(f"Network {slot}", INFO, "VirtIO, one queue", f"multiqueue (queues={min(vcpus, 8)}) spreads traffic over the vCPUs"))
            else:
                F(Finding(f"Network {slot}", OK, "VirtIO" + (f", {q} queues" if q else ""), "fast"))
        elif legacy:
            F(Finding(f"Network {slot}", INFO, model, "old Windows: keep the emulated card it has drivers for"))
        elif model in EMULATED_NICS:
            F(Finding(f"Network {slot}", WARN if model != "rtl8139" else BAD, f"{model} (emulated)",
                      "emulated network card: more CPU per packet. Move to VirtIO (same MAC)"))
        else:
            F(Finding(f"Network {slot}", INFO, model, ""))

    # ---- CPU
    cpu = str(cfg.get("cpu", "") or "")
    ctype = _opts(cpu)[0].removeprefix("cputype=") if cpu else ""
    if not ctype or ctype in SLOW_CPUS:
        F(Finding("CPU type", BAD, ctype or "not set (QEMU default kvm64)",
                  "kvm64 hides AES, AVX and other modern features: encryption, compression and SQL run slower. "
                  "Use x86-64-v2-AES"))
    elif ctype == "host":
        F(Finding("CPU type", WARN if mixed_cpus else OK, "host",
                  "fastest, but your nodes have different CPU models, so live migration fails between them"
                  if mixed_cpus else "fastest; fine while all nodes have the same CPU"))
    else:
        F(Finding("CPU type", OK, ctype, ""))

    # ---- topology
    lay = f"{sockets} socket(s) × {cores} cores = {vcpus} vCPU, host has {node_threads} threads"
    if node_threads and vcpus > node_threads:
        F(Finding("vCPUs", BAD, lay, "more vCPUs than the host has threads: the VM waits on itself. Lower the count"))
    elif node_threads and vcpus >= 4 and vcpus * 4 >= node_threads * 3:
        F(Finding("vCPUs", WARN, lay, "close to every host thread: the VM competes with the host and the other VMs. "
                                      "Give it fewer vCPUs unless it really uses them"))
    else:
        F(Finding("vCPUs", OK, lay, ""))
    numa = str(cfg.get("numa", "0")) == "1"
    if sockets > 1 and not numa:
        F(Finding("Sockets / NUMA", WARN, f"{sockets} sockets, NUMA off",
                  "the guest sees several CPU sockets that don't match the host: use one socket, or turn NUMA on"))
    elif sockets > 1:
        F(Finding("Sockets / NUMA", OK, f"{sockets} sockets, NUMA on", ""))

    # ---- memory
    mem, balloon = int(cfg.get("memory", 512) or 512), cfg.get("balloon")
    if balloon not in (None, "", 0, "0") and int(balloon) < mem and win:
        F(Finding("Memory", WARN, f"{mem} MiB, balloon down to {balloon} MiB",
                  "ballooning needs the balloon driver and service in Windows; fixed memory is steadier"))
    else:
        F(Finding("Memory", OK, f"{mem} MiB fixed", ""))

    # ---- guest agent
    agent = str(cfg.get("agent", "0") or "0")
    on = agent.startswith("1") or "enabled=1" in agent
    if not on and legacy:
        F(Finding("Guest agent", INFO, "off", "the QEMU guest agent doesn't support this Windows version"))
    elif not on:
        F(Finding("Guest agent", WARN if win else INFO, "off",
                  "Proxmox can't shut the VM down cleanly or show its IP, and Ferry can't check drivers. "
                  "Turn it on and install the QEMU guest agent in the VM"))
    else:
        F(Finding("Guest agent", OK, "on", ""))

    # ---- machine / extras
    machine = str(cfg.get("machine", "") or "")
    if "viommu=" in machine:
        F(Finding("Virtual IOMMU", WARN, machine.split(",", 1)[1],
                  "adds overhead to every disk and network operation; only needed for device passthrough inside the VM"))
    for k in sorted(cfg):
        if re.fullmatch(r"(ide|sata|scsi)\d+", k):
            vol, kv = _opts(cfg[k])
            if kv.get("media") == "cdrom" and vol != "none" and not vol.startswith("cdrom"):
                F(Finding(f"CD {k}", INFO, vol.split("/")[-1][:60], "install ISO still attached: eject it so the VM "
                                                                    "doesn't depend on that storage"))
    if state == "running" and str(cfg.get("onboot", "0")) != "1":
        F(Finding("Start at boot", INFO, "off", "the VM stays off after the host restarts"))
    from .winopt import ferry_temp_disk

    if ferry_temp_disk(cfg):
        F(Finding("Temporary disk", WARN, "still attached", "Ferry's driver-install disk: remove it after the switch"))

    a.fixes = recommended_fixes(a, cfg)
    w = a.worst
    if legacy:
        a.verdict, a.tone = "Legacy, no change", "muted"
    elif w == BAD:
        a.verdict, a.tone = "Needs work", "fail"
    elif w == WARN:
        a.verdict, a.tone = "Could be better", "warn"
    else:
        a.verdict, a.tone = "Good", "ok"
    return a


def recommended_fixes(a: VMAudit, cfg: dict) -> list[str]:
    """Fix ids that apply to this VM (the Optimize page shows them; defaults per FIXES)."""
    if a.os not in ("Windows", "Linux"):
        return []
    out = []
    st = {f.setting: f.status for f in a.findings}
    main = {s[5:]: v for s, v in st.items() if s.startswith("Disk ") and " " not in s[5:]}   # slot -> status
    virtio = a.ostype != "l24"               # a 2.4 kernel has no VirtIO drivers: its disks and cards stay
    if virtio and any(v in (WARN, BAD) for v in main.values()):
        out.append("disks")
    if virtio and any(s.startswith("Network ") and v in (WARN, BAD) for s, v in st.items()):
        out.append("nics")
    if st.get("Guest agent") in (WARN, INFO) and not _agent_on(cfg):
        out.append("agent")
    if st.get("Temporary disk"):
        out.append("tempdisk")
    if any(s.endswith(" cache") and v == BAD for s, v in st.items()):
        out.append("cache")
    # discard on the disks the 'disks' fix doesn't move (it turns discard on for the ones it moves)
    from .winopt import TEMP_SLOT, ferry_temp_disk

    temp = f"Disk {TEMP_SLOT} discard" if ferry_temp_disk(cfg) else ""     # Ferry's own disk is removed, not tuned
    if any(s.endswith(" discard") and v == WARN and s != temp and not re.match(r"(ide|sata)\d", s[5:])
           for s, v in st.items()):
        out.append("discard")
    if st.get("CPU type") in (WARN, BAD):
        out.append("cpu")
    if st.get("Sockets / NUMA") == WARN:
        out += ["sockets", "numa"]
    return out


def _agent_on(cfg: dict) -> bool:
    a = str(cfg.get("agent", "0") or "0")
    return a.startswith("1") or "enabled=1" in a


def node_load(vms: list[dict], threads: dict[str, int]) -> dict[str, tuple[int, int]]:
    """node -> (vCPUs of running VMs, host threads)."""
    out = {n: [0, t] for n, t in threads.items()}
    for v in vms:
        if v.get("status") == "running" and v.get("node") in out:
            out[v["node"]][0] += topology(v["cfg"])[2]
    return {n: (a, b) for n, (a, b) in out.items()}


def audit_cluster(vms: list[dict], nodes: dict[str, dict]) -> tuple[list[VMAudit], dict[str, tuple[int, int]]]:
    """vms: [{node, vmid, status, cfg}], nodes: {name: {cpus, model}}. Windows VMs first, then by node and id."""
    threads = {n: int(v.get("cpus") or 0) for n, v in nodes.items()}
    mixed = len({v.get("model") for v in nodes.values() if v.get("model")}) > 1
    out = [audit_vm(v["node"], v["vmid"], v.get("status", ""), v["cfg"], threads.get(v["node"], 0), mixed) for v in vms
           if not v["cfg"].get("template")]
    order = {"Windows": 0, "Windows (legacy)": 1, "Linux": 2, "Other": 3}
    out.sort(key=lambda a: (order.get(a.os, 9), -RANK.get(a.worst, 0), a.node, a.vmid))
    return out, node_load(vms, threads)


# ------------------------------------------------------------------ export
SUMMARY_HEADERS = ["Node", "VMID", "Name", "State", "OS", "Verdict", "Problems", "Warnings", "vCPU layout", "CPU type",
                   "Disks", "Network", "Guest agent", "What to change"]
SUMMARY_WIDTHS = [8, 7, 24, 9, 16, 16, 9, 9, 34, 18, 40, 22, 11, 70]
DETAIL_HEADERS = ["Node", "VMID", "Name", "Setting", "Status", "Now", "Advice"]
DETAIL_WIDTHS = [8, 7, 24, 22, 9, 46, 90]


def export_rows(audits: list[VMAudit], load: dict[str, tuple[int, int]]):
    """Three sheets: summary per VM, every finding, and host load."""
    label = {OK: "ok", INFO: "note", WARN: "warning", BAD: "problem"}
    summ = [list(SUMMARY_HEADERS)]
    det = [list(DETAIL_HEADERS)]
    for a in audits:
        get = {f.setting: f for f in a.findings}
        dsk = "; ".join(f"{f.setting[5:]}: {f.now}" for f in a.findings if re.fullmatch(r"Disk \w+", f.setting))
        net = "; ".join(f.now for f in a.findings if f.setting.startswith("Network "))
        summ.append([a.node, a.vmid, a.name, a.state, a.os, a.verdict, a.count(BAD), a.count(WARN),
                     get["vCPUs"].now if "vCPUs" in get else "", get["CPU type"].now if "CPU type" in get else "",
                     dsk, net, get["Guest agent"].now if "Guest agent" in get else "",
                     "; ".join(FIXES[x][0] for x in a.fixes)])
        for f in a.findings:
            det.append([a.node, a.vmid, a.name, f.setting, label.get(f.status, f.status), f.now, f.advice])
    host = [["Node", "Host threads", "vCPUs of running VMs", "Ratio", "Verdict"]]
    for n, (used, th) in sorted(load.items()):
        r = used / th if th else 0
        host.append([n, th, used, round(r, 2), "overloaded" if r > 3 else ("busy" if r > 1.5 else "ok")])
    return summ, det, host
