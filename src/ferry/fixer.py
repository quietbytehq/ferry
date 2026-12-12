"""Apply the Optimize page's fixes to one Proxmox VM.

Order of a run: check drivers -> remember network settings -> Windows settings -> clean shutdown -> optional backup
-> new config in two steps (attach the new disk entries first, detach the old ones second, so a disk never ends up
as an orphan) -> check that every disk is attached exactly once -> boot -> put the network settings back.
If Windows doesn't come back, the exact previous configuration is restored. Only Ferry's own 1 GiB temporary disk
is ever deleted.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from . import netkeep
from .audit import disks as audit_disks, nics as audit_nics, os_kind, topology
from .events import Events
from .paths import data_dir
from . import linuxopt
from .winopt import (MARKER, TEMP_SLOT, driver_facts, drivers_installed, drivers_verdict, ferry_temp_disk, plan_switch,
                     windows_tweaks)

DRIVER_FIXES = {"disks", "nics"}
CPU_TYPES = ("x86-64-v2-AES", "x86-64-v3", "host")
MANAGED = re.compile(r"(ide|sata|scsi|virtio|net|unused)\d+|scsihw|boot|cpu|sockets|cores|numa|agent")

VBS_OFF_PS = r"""
$k = 'HKLM:\SYSTEM\CurrentControlSet\Control\DeviceGuard'
New-Item -Path "$k\Scenarios\HypervisorEnforcedCodeIntegrity" -Force | Out-Null
Set-ItemProperty -Path "$k\Scenarios\HypervisorEnforcedCodeIntegrity" -Name Enabled -Value 0 -Type DWord
Set-ItemProperty -Path $k -Name EnableVirtualizationBasedSecurity -Value 0 -Type DWord
'VBSOFF'
"""


@dataclass
class FixOptions:
    fixes: set = field(default_factory=set)
    cpu_type: str = "x86-64-v2-AES"
    backup_storage: str | None = None
    keep_ip: bool = True
    tweaks: bool = True                 # High performance power plan, hibernation and fast startup off
    remove_vmware_tools: bool = False
    vbs_off: bool = False
    drivers_confirmed: bool = False     # ignored since 0.11.3: the drivers must be seen through the guest agent
    boot_timeout: int = 300


# ------------------------------------------------------------------ pure planning
def plan(cfg: dict, opt: FixOptions) -> tuple[dict, list[str]]:
    """(settings to set, keys to remove afterwards). Settings are applied first, removals second."""
    sets: dict = {}
    deletes: list[str] = []
    s, c, vcpus = topology(cfg)
    want_disks, want_nics = "disks" in opt.fixes, "nics" in opt.fixes
    if want_disks or want_nics:
        changes, dele, _ = plan_switch(cfg, vcpus, disks=want_disks, nics=want_nics)
        sets.update(changes)
        deletes += [d for d in dele if d != TEMP_SLOT]
    if "tempdisk" in opt.fixes and ferry_temp_disk(cfg):   # never a disk Ferry didn't make
        deletes.append(TEMP_SLOT)
    # option changes on every real disk, at the slot it has after the move (audit M7, M8)
    final = {slot: str(cfg[slot]) for slot, _, _ in audit_disks(cfg) if slot not in deletes and slot != TEMP_SLOT}
    final.update({k: str(v) for k, v in sets.items()
                  if re.fullmatch(r"(ide|sata|scsi|virtio)\d+", k) and "media=cdrom" not in str(v)})
    for slot, val in final.items():
        kv = dict(o.partition("=")[::2] for o in val.split(",")[1:])
        want = {}
        if "cache" in opt.fixes and kv.get("cache") == "unsafe":
            want["cache"] = "none"
        if "discard" in opt.fixes and kv.get("discard") != "on":
            want["discard"] = "on"
        if want_disks and slot.startswith("scsi"):       # the controller becomes VirtIO SCSI single for all of them
            want.update({k: v for k, v in (("discard", "on"), ("ssd", "1"), ("iothread", "1")) if kv.get(k) != v})
        if want:
            new = _set_opts(val, **want)
            if new != str(cfg.get(slot)):
                sets[slot] = new
    if "cpu" in opt.fixes:
        if opt.cpu_type not in CPU_TYPES:
            raise ValueError(f"unknown CPU type {opt.cpu_type}")
        # keep what the admin added to the cpu line (flags=…, hidden=…), change only the model
        extra = [o for o in str(cfg.get("cpu", "")).split(",")[1:] if o and not o.startswith("cputype=")]
        sets["cpu"] = ",".join([opt.cpu_type] + extra)
    if "sockets" in opt.fixes and s > 1:
        sets["sockets"], sets["cores"] = 1, s * c
        if str(cfg.get("numa", "0")) == "1":
            sets["numa"] = 0
    elif "numa" in opt.fixes and s > 1:
        sets["numa"] = 1
    agent = str(cfg.get("agent", "0") or "0")
    if ("agent" in opt.fixes or want_disks or want_nics) and not (agent.startswith("1") or "enabled=1" in agent):
        keep = [o for o in agent.split(",") if "=" in o and not o.startswith("enabled=")]   # fstrim…, type=…
        sets["agent"] = ",".join(["enabled=1"] + keep)
    return sets, deletes


def _set_opts(val: str, **want) -> str:
    """A disk line with these options set and everything else kept, volume first."""
    parts = str(val).split(",")
    keep = [o for o in parts[1:] if o.partition("=")[0] not in want]
    return ",".join([parts[0], *keep, *(f"{k}={v}" for k, v in want.items())])


VOLATILE = ("digest", "lock", "meta", "vmgenid")


def drift(seen: dict, now: dict) -> list[str]:
    """Config keys that differ between what the user looked at and what the VM has now (audit H6)."""
    keys = (set(seen) | set(now)) - set(VOLATILE)
    return sorted(k for k in keys if str(seen.get(k, "")) != str(now.get(k, "")))


def preview(cfg: dict, opt: FixOptions) -> list[str]:
    """Plain lines for the confirmation dialog: 'key: old -> new' and removals."""
    sets, deletes = plan(cfg, opt)
    lines = []
    for k, v in sets.items():
        old = cfg.get(k)
        if str(old) != str(v):
            lines.append(f"{k}: {old if old is not None else '(not set)'}  →  {v}")
    for k in deletes:
        what = (f"Ferry's temporary disk {cfg.get(k)} (deleted)" if k == TEMP_SLOT
                else f"{cfg.get(k)}  (detached here, kept as above)")
        lines.append(f"{k}: remove {what}")
    return lines


def steps(cfg: dict, opt: FixOptions, running: bool) -> list[str]:
    """The order of a run in plain words, for the preview, the dry run and the report. Empty: nothing to change."""
    if not preview(cfg, opt):
        return []
    need = bool(opt.fixes & DRIVER_FIXES)
    win = os_kind(str(cfg.get("ostype", ""))) == "Windows"
    keep = win and "nics" in opt.fixes and opt.keep_ip
    out = []
    if need:
        out.append(f"Check inside the running {'Windows' if win else 'Linux'} that the VirtIO drivers are there (read-only)")
    if keep and running:
        out.append("Save the static IP settings inside Windows (read-only)")
    if running:
        out.append("Shut the VM down cleanly")
    if opt.backup_storage:
        out.append(f"Back up to {opt.backup_storage} (stop mode): the restore point, taken before any change")
    out.append("Make the configuration changes, then check every disk and MAC address")
    if running or need:
        out.append("Start the VM and wait for it" + ("; put everything back if the guest doesn't come back" if need else ""))
    if keep:
        out.append("Put the static IP settings back on the new network card and check them")
    extras = [t for t, on in (("power plan, hibernation and fast startup", opt.tweaks),
                              ("uninstall VMware Tools", opt.remove_vmware_tools),
                              ("Memory Integrity / VBS off", opt.vbs_off)) if on and win]
    if extras and (running or need):
        out.append("Last, inside Windows: " + "; ".join(extras) + " (not undone by a rollback)")
    return out


def simulate(cfg: dict, sets: dict, deletes: list[str]) -> dict:
    """The configuration as Proxmox would hold it after the change. A detached disk that nothing else uses turns
    into an 'unused' entry, as in Proxmox; Ferry's temporary disk goes away."""
    out = {k: v for k, v in cfg.items()}
    out.update({k: v for k, v in sets.items()})
    temp = ferry_temp_disk(cfg)
    for k in deletes:
        val = str(out.pop(k, ""))
        vol = val.split(",")[0]
        is_disk = re.fullmatch(r"(ide|sata|scsi|virtio)\d+", k) and "media=cdrom" not in val and vol not in ("", "none")
        if is_disk and vol != temp and not any(str(v).split(",")[0] == vol for v in out.values()):
            n = 0
            while f"unused{n}" in out:
                n += 1
            out[f"unused{n}"] = vol
    return out


class Recorder(Events):
    """Passes everything on to the real listener and keeps the lines for the run's report."""

    def __init__(self, inner: Events | None, lines: list):
        self.inner, self.lines = inner or Events(), lines

    def _keep(self, level, text):
        self.lines.append({"time": time.strftime("%H:%M:%S"), "level": level, "text": str(text)})

    def log(self, message, level="info"):
        self._keep(level, message)
        self.inner.log(message, level)

    def stage(self, text):
        self._keep("stage", text)
        self.inner.stage(text)

    def progress(self, label, done, total):
        self.inner.progress(label, done, total)

    def is_cancelled(self):
        return self.inner.is_cancelled()


def disk_volumes(cfg: dict) -> dict[str, list[str]]:
    """volume -> config keys that use it (disks and unused entries; CD drives left out)."""
    out: dict[str, list[str]] = {}
    for k in cfg:
        if re.fullmatch(r"(ide|sata|scsi|virtio|unused)\d+", k):
            val = str(cfg[k])
            if "media=cdrom" in val or val.startswith("none"):
                continue
            out.setdefault(val.split(",")[0], []).append(k)
    return out


def verify(before: dict, after: dict) -> list[str]:
    """Problems after the change: every disk of `before` (except the temporary one) attached exactly once and never
    as 'unused', and every network card's MAC still there."""
    problems = []
    temp = ferry_temp_disk(before)
    now = disk_volumes(after)
    for vol, keys in disk_volumes(before).items():
        if vol == temp or all(k.startswith("unused") for k in keys):
            continue
        got = now.get(vol, [])
        attached = [k for k in got if not k.startswith("unused")]
        if len(attached) != 1:
            problems.append(f"{vol} is attached {len(attached)} times ({', '.join(got) or 'nowhere'})")
        if any(k.startswith("unused") for k in got):
            problems.append(f"{vol} is also listed as unused ({', '.join(got)})")
    def macs(cfg):
        from collections import Counter

        out = Counter()
        for k in cfg:
            if re.fullmatch(r"net\d+", k):
                m = re.search(r"=([0-9A-Fa-f:]{17})", str(cfg[k]).split(",")[0])
                if m:
                    out[m.group(1).upper()] += 1
        return out
    lost = macs(before) - macs(after)          # a Counter: two cards with one MAC must both still be there
    if lost:
        problems.append(f"network card MAC(s) missing: {', '.join(sorted(lost))}")
    return problems


def restore_plan(before: dict, now: dict) -> tuple[dict, list[str]]:
    """How to get from `now` back to `before` for the settings Ferry touches (temporary disk excluded)."""
    sets = {k: v for k, v in before.items() if MANAGED.fullmatch(k) and k != TEMP_SLOT and str(now.get(k)) != str(v)
            and not k.startswith("unused")}
    deletes = [k for k in now if MANAGED.fullmatch(k) and k not in before and k != TEMP_SLOT and not k.startswith("unused")]
    return sets, deletes


# ------------------------------------------------------------------ actions
def _agent_on(cfg: dict) -> bool:
    a = str(cfg.get("agent", "0") or "0")
    return a.startswith("1") or "enabled=1" in a


def inspect(dst, vmid: int, want_ip: bool = False) -> dict:
    """Read-only facts for the fix dialog."""
    cfg = dst.config(vmid)
    st = dst.status(vmid)
    kind = os_kind(str(cfg.get("ostype", "")))
    agent = st == "running" and _agent_on(cfg) and dst.agent_ping(vmid)
    drivers, drivers_detail, facts, probe, probe_error = None, "", None, None, ""
    if agent and kind == "Windows":
        try:
            facts = driver_facts(dst, vmid)
            drivers, drivers_detail = drivers_verdict(facts)
        except Exception:  # noqa: BLE001
            drivers = None
    elif agent and kind == "Linux":
        try:
            probe = dst.agent_exec(vmid, linuxopt.probe_command(), timeout=120)
            drivers, drivers_detail = linuxopt.parse_probe(probe)
        except Exception as e:  # noqa: BLE001
            drivers, probe_error = False, linuxopt.refused(e)
            drivers_detail = probe_error
    try:
        pending = dst.pending(vmid) if st == "running" else []
    except Exception:  # noqa: BLE001
        pending = []
    try:
        backups = dst.backup_storages()
    except Exception:  # noqa: BLE001
        backups = []
    return {"cfg": cfg, "status": st, "agent": agent, "drivers": drivers, "drivers_detail": drivers_detail,
            "driver_facts": facts, "linux_probe": probe, "linux_error": probe_error, "os": kind,
            "temp_disk": bool(ferry_temp_disk(cfg)), "backups": backups,
            "prepared": MARKER + "=" in str(cfg.get("description", "")), "node": dst.node,
            "pending": [k for k in pending if k != "description"], "network_retry": network_to_retry(vmid, dst) if agent else None,
            "guest_ip": _guest_ip(dst, cfg) if (want_ip and st == "running" and kind == "Windows"
                                                and drivers is not True) else None}


def driver_proof(info: dict, fixes) -> tuple[bool | None, str]:
    """From inspect()'s facts: are the drivers that the chosen changes need proven? None: no way to tell yet."""
    disks, nics = "disks" in fixes, "nics" in fixes
    if not (disks or nics):
        return True, ""
    if info.get("driver_facts"):
        return drivers_verdict(info["driver_facts"], disks, nics)
    if info.get("linux_probe") is not None:
        try:
            return linuxopt.parse_probe(info["linux_probe"], disks, nics)
        except RuntimeError as e:
            return False, str(e)
    if info.get("linux_error"):
        return False, info["linux_error"]
    if info.get("drivers") is not None:             # facts without detail: the overall answer stands
        return bool(info["drivers"]), str(info.get("drivers_detail") or "")
    return None, ""


def _guest_ip(dst, cfg: dict) -> str | None:
    from .guest import find_guest_ip

    return find_guest_ip(dst, cfg)


def _apply(dst, vmid: int, sets: dict, deletes: list[str], ev: Events) -> None:
    """Attach first, detach second; then remove only the temporary disk's 'unused' entry."""
    temp_vol = None
    cur = dst.config(vmid)
    if TEMP_SLOT in deletes:
        temp_vol = ferry_temp_disk(cur)       # checked again right before the change
        if not temp_vol:
            deletes = [d for d in deletes if d != TEMP_SLOT]
            ev.log(f"{TEMP_SLOT} is no longer Ferry's temporary disk, so it is left alone", "warn")
    if sets:
        dst.set_config(vmid, **{k: v for k, v in sets.items()})
    if deletes:
        dst.set_config(vmid, delete=",".join(deletes))
    if temp_vol:
        after = dst.config(vmid)
        for k, v in after.items():
            if k.startswith("unused") and str(v).split(",")[0] == temp_vol:
                dst.set_config(vmid, delete=k)     # Ferry's own 1 GiB disk: really deleted
                ev.log(f"Removed Ferry's temporary disk {temp_vol}", "ok")


def _rollback(dst, vmid: int, before: dict, ev: Events, start: bool) -> None:
    ev.stage("Restoring the previous configuration")
    try:
        if dst.status(vmid) == "running":
            dst.stop(vmid)
            time.sleep(5)
        sets, deletes = restore_plan(before, dst.config(vmid))
        _apply(dst, vmid, sets, [d for d in deletes if not d.startswith("unused")], ev)
        if start:
            dst.start(vmid)
        ev.log("Previous configuration restored", "ok")
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"Restoring the previous configuration failed too: {e}. Check VM {vmid} in Proxmox; "
                           f"the settings before Ferry's change are in the Optimize log.") from e


def _log_file(vmid: int) -> "object":
    d = data_dir() / "optimize"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d / f"{time.strftime('%Y%m%dT%H%M%S')}-vm{vmid}.json"


def reapply_network(dst, vmid: int, saved: list[dict], ev: Events) -> dict:
    """Put saved static IP settings back on the adapters with the same MAC. Returns {"ok": [...], "problems": [...]}."""
    ev.stage("Putting the network settings back on the new network card")
    try:
        code, out = dst.agent_exec(vmid, netkeep.ps_command(netkeep.reapply_script(saved)), timeout=180,
                                   with_code=True)
        good, bad = netkeep.parse_reapply(out)
    except Exception as e:  # noqa: BLE001
        good, bad = [], [f"FAIL {e}"]
    if not any(b.startswith(("FAIL", "NOTFOUND")) for b in bad):
        try:   # read back what Windows will really use (read-only)
            miss = netkeep.missing_settings(saved, dst.agent_exec(vmid, netkeep.ps_command(netkeep.VERIFY_PS),
                                                                  timeout=60))
        except Exception as e:  # noqa: BLE001
            miss, bad = [], bad + [f"GHOST_KEPT could not read the settings back ({e})"]
        for mac in miss:
            good = [g for g in good if not g.startswith(f"OK {mac}")]
            bad.append(f"FAIL {mac} Windows still has DHCP on or lacks the address after the change")
    for g in good:
        ev.log(g, "ok")
    for b in bad:
        ev.log(b, "warn")
    if any(b.startswith(("FAIL", "NOTFOUND")) for b in bad):
        ev.log("Some settings couldn't be put back. Use 'Put the network settings back' in the Fix dialog to try "
               "again, or enter them by hand: " + netkeep.describe(saved), "warn")
    return {"ok": good, "problems": bad}


def saved_network(vmid: int, dst=None) -> list[dict] | None:
    """The static network settings Ferry saved for this VM in its latest Optimize run that saved any."""
    d = data_dir() / "optimize"
    for f in sorted(d.glob(f"*-vm{vmid}.json"), reverse=True):
        try:
            rep = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if rep.get("network"):
            if dst is not None:
                # the same VMID on another cluster, or reused for another VM, is not this VM (audit M10)
                if rep.get("cluster") not in (None, _cluster_id(dst)):
                    continue
                try:
                    if rep.get("vm") and str(dst.config(vmid).get("name") or vmid) != str(rep["vm"]):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            return rep["network"] if netkeep.static_adapters(rep["network"]) else None
    return None


def _cluster_id(dst) -> str:
    ep = getattr(dst, "ep", None)
    return str(getattr(ep, "host", "") or "")


def network_to_retry(vmid: int, dst=None) -> list[dict] | None:
    """Saved static settings that Windows doesn't hold. With a connection and a guest agent this is checked inside
    Windows (read-only); without one, any saved settings count, so the dialog can open and check."""
    saved = saved_network(vmid, dst)
    if not saved or dst is None:
        return saved
    try:
        out = dst.agent_exec(vmid, netkeep.ps_command(netkeep.VERIFY_PS), timeout=60)
        return saved if netkeep.missing_settings(saved, out) else None
    except Exception:  # noqa: BLE001
        return None


def retry_network(dst, vmid: int, ev: Events) -> str:
    saved = saved_network(vmid, dst)
    if not saved:
        return "Nothing to put back."
    if not dst.agent_ping(vmid):
        raise RuntimeError("The guest agent doesn't answer: start the VM and wait until Windows is up")
    res = reapply_network(dst, vmid, saved, ev)
    if any(b.startswith(("FAIL", "NOTFOUND")) for b in res["problems"]):
        raise RuntimeError("Some settings still couldn't be put back. Enter them by hand: " + netkeep.describe(saved))
    return "Network settings put back: " + netkeep.describe(saved)


def power_off(dst, vmid: int, ev: Events, button_wait: int = 120, user_wait: int = 900) -> None:
    """Clean shutdown. If Windows ignores the request (Windows Server at the logon screen, an update, a dialog),
    ask the user to shut it down from inside and keep watching: no failure, no forced stop."""
    try:
        dst.shutdown(vmid, timeout=button_wait)
        return
    except TimeoutError:
        pass
    ev.log(f"Windows ignored the shutdown request. Please shut it down yourself now: Proxmox → VM {vmid} → Console → "
           "Start → Shut down. Ferry waits up to 15 minutes and carries on by itself when the VM is off.", "warn")
    ev.stage("Waiting for you to shut Windows down inside the VM")
    t0 = time.time()
    while time.time() - t0 < user_wait:
        ev.check_cancel()
        if dst.status(vmid) == "stopped":
            ev.log("The VM is off", "ok")
            return
        time.sleep(10)
    raise RuntimeError(f"VM {vmid} is still running after waiting {user_wait // 60} minutes, so nothing was changed. "
                       "Shut Windows down from inside the VM, then click Apply again")


def restart_vm(dst, vmid: int, ev: Events) -> str:
    """Full power-off and start, so changes that wait for a restart (CD drive, agent, controller) take effect."""
    ev.stage("Restarting the VM so the CD drive and the guest agent setting take effect")
    power_off(dst, vmid, ev)
    dst.start(vmid)
    ev.log("VM restarted", "ok")
    return ("VM restarted. In Windows, open the CD drive and run virtio-win-guest-tools.exe, then come back and "
            "apply the changes.")


def prepare(dst, vmid: int, restart: bool, ev: Events) -> str:
    """Step 1 for disks/network: attach the virtio-win ISO and a temporary VirtIO disk, turn the agent on."""
    from .winopt import prepare_virtio

    ev.stage("Attaching the virtio-win drivers")
    prepare_virtio(dst, vmid, None, None, ev)
    if restart and dst.status(vmid) == "running":
        restart_vm(dst, vmid, ev)
    return ("Drivers attached. In Windows, open the CD drive and run virtio-win-guest-tools.exe "
            "(it installs the drivers and the guest agent), then come back and apply the changes.")


def apply_fixes(dst, vmid: int, opt: FixOptions, ev: Events, expected: dict | None = None) -> dict:
    """Run the fixes; returns a summary dict (also written to the Optimize log).
    expected: the configuration the user's preview was made from; any difference stops the run before a change."""
    before = dst.config(vmid)
    if expected is not None:
        changed = drift(expected, before)
        if changed:
            raise RuntimeError("This VM's configuration changed since you looked at it (" + ", ".join(changed[:6])
                               + "). Nothing was changed. Click 'Check again', read the preview, then apply")
    name = str(before.get("name") or vmid)
    was_running = dst.status(vmid) == "running"
    need_drivers = bool(opt.fixes & DRIVER_FIXES)
    win = os_kind(str(before.get("ostype", ""))) == "Windows"
    linux = str(before.get("ostype", "")) == "l26"
    rep = {"vm": name, "vmid": vmid, "node": dst.node, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
           "fixes": sorted(opt.fixes), "before": before, "result": "failed", "cluster": _cluster_id(dst),
           "activity": []}
    ev = Recorder(ev, rep["activity"])
    path = _log_file(vmid)

    def save():
        try:
            path.write_text(json.dumps(rep, indent=1, default=str))
        except OSError:
            pass

    try:
        rep["steps"] = steps(before, opt, was_running)
        agent = was_running and _agent_on(before) and dst.agent_ping(vmid)
        if need_drivers:
            if not (win or linux):
                raise RuntimeError("Disk and network changes are only for Windows 10/11, Server 2016 or newer, and "
                                   "Linux with a 2.6 or newer kernel")
            guest = "Windows" if win else "Linux"
            ev.stage(f"Checking the VirtIO drivers inside {guest}")
            # no switch without proof: a disk on VirtIO without its driver means the guest can't boot
            if not was_running:
                raise RuntimeError(f"Start the VM first: Ferry checks inside the running {guest} that the VirtIO "
                                   "drivers are there before it switches the disks or network")
            if not agent:
                raise RuntimeError("The guest agent doesn't answer, so Ferry can't see whether the VirtIO drivers are "
                                   + ("installed. Run virtio-win-guest-tools.exe from the virtio-win CD inside Windows "
                                      "(it installs the drivers and the agent), then try again" if win else
                                      "in the start-up image. Install and start qemu-guest-agent inside Linux, then "
                                      "try again"))
            if win:
                ok, detail = drivers_installed(dst, vmid, boot_disk="disks" in opt.fixes, net="nics" in opt.fixes)
                if not ok:
                    raise RuntimeError(f"{detail}. Run virtio-win-guest-tools.exe from the CD drive inside Windows first.")
            else:
                ok, detail = linuxopt.drivers_ready(dst, vmid, disks="disks" in opt.fixes, nics="nics" in opt.fixes)
                if not ok:
                    raise RuntimeError(detail)
            ev.log(detail, "ok")

        saved_net = None
        if win and need_drivers and "nics" in opt.fixes and opt.keep_ip:
            if agent:
                ev.stage("Saving the network settings inside Windows")
                code, out = dst.agent_exec(vmid, netkeep.ps_command(netkeep.CAPTURE_PS), timeout=120, with_code=True)
                saved_net = netkeep.parse_capture(out)
                rep["network"] = saved_net
                save()
                ev.log(f"Saved: {netkeep.describe(saved_net)}", "ok")
            else:
                ev.log("The guest agent doesn't answer, so the network settings can't be saved: note any static "
                       "IP address now, you may have to enter it again", "warn")

        sets, deletes = plan(before, opt)
        if not sets and not deletes:
            rep["result"] = "nothing to change"
            save()
            return rep

        if was_running:
            ev.stage("Shutting the VM down cleanly")
            power_off(dst, vmid, ev)
        if opt.backup_storage:
            ev.stage(f"Backing up VM {vmid} to {opt.backup_storage} (stop mode)")
            try:
                rep["backup"] = dst.backup(vmid, opt.backup_storage, ev)
            except Exception as e:  # noqa: BLE001
                # nothing in the VM's configuration changed yet: bring it back as it was (audit M2)
                ev.log(f"Backup failed: {e}", "error")
                if was_running:
                    try:
                        dst.start(vmid)
                        ev.log("VM started again, unchanged", "ok")
                    except Exception as e2:  # noqa: BLE001
                        ev.log(f"Couldn't start the VM again ({e2}): start it in Proxmox", "error")
                raise RuntimeError(f"The backup failed ({e}). Nothing was changed"
                                   + (" and the VM was started again." if was_running else ".")) from e
            save()
            ev.log(f"Backup: {rep['backup']} (restore point)", "ok")

        now = dst.config(vmid)
        changed = drift(before, now)
        if changed:      # someone edited the VM during the shutdown or the backup: the plan no longer fits
            if was_running:
                try:
                    dst.start(vmid)
                except Exception:  # noqa: BLE001
                    pass
            raise RuntimeError("The VM's configuration was changed by someone else during the run ("
                               + ", ".join(changed[:6]) + "). Ferry changed nothing"
                               + (" and started the VM again." if was_running else "."))
        ev.stage("Changing the VM configuration")
        try:
            _apply(dst, vmid, sets, deletes, ev)
        except Exception as e:  # noqa: BLE001
            ev.log(f"Proxmox refused the change: {e}", "error")
            _rollback(dst, vmid, before, ev, start=was_running)
            raise RuntimeError(f"Proxmox refused the change ({e}); the previous configuration is back") from e
        after = dst.config(vmid)
        problems = verify(before, after)
        if problems:
            ev.log("Check after the change failed: " + "; ".join(problems), "error")
            _rollback(dst, vmid, before, ev, start=was_running)
            raise RuntimeError("The new configuration didn't check out (" + "; ".join(problems) +
                               "); the previous configuration is back")
        for k, v in sets.items():
            ev.log(f"{k}: {v}")
        rep["after"] = after
        save()

        if not was_running and not need_drivers:
            rep["result"] = "success"
            save()
            return rep

        # proof that the guest booted: the agent if it answered before (or the driver tools just installed it),
        # otherwise only that the VM keeps running
        expect_agent = agent or need_drivers
        ev.stage(f"Starting the VM, waiting up to {opt.boot_timeout}s for {'Windows' if win else 'the guest'}")
        try:
            dst.start(vmid)
        except Exception as e:  # noqa: BLE001
            ev.log(f"The VM didn't start with the new configuration: {e}", "error")
            _rollback(dst, vmid, before, ev, start=was_running)
            raise RuntimeError(f"The VM didn't start with the new configuration ({e}); the previous configuration "
                               "is back" + (" and the VM was started again" if was_running else "")) from e
        t0 = time.time()
        up = False
        while time.time() - t0 < opt.boot_timeout:
            time.sleep(10)
            if expect_agent and dst.agent_ping(vmid):
                up = True
                break
            if not expect_agent and time.time() - t0 >= 90:
                up = dst.status(vmid) == "running"
                break
        if not up:
            ev.log("The guest did not come back within the time limit", "error")
            _rollback(dst, vmid, before, ev, start=True)
            raise RuntimeError(f"{'Windows' if win else 'The guest'} didn't come back within the time limit; the "
                               "previous configuration is back and the VM was started again")
        ev.log("The VM is up", "ok")

        if saved_net and netkeep.static_adapters(saved_net):
            rep["network_restored"] = reapply_network(dst, vmid, saved_net, ev)
        elif saved_net:
            ev.log("All network cards use DHCP: nothing to put back", "ok")

        # Windows settings come last: the backup and any rollback above hold Windows as it was (audit M1)
        agent = dst.agent_ping(vmid)
        if agent and win and (opt.tweaks or opt.remove_vmware_tools):
            ev.stage("Applying Windows settings through the guest agent")
            rep["tweaks"] = windows_tweaks(dst, vmid, ev, opt.remove_vmware_tools, power=opt.tweaks)
        if agent and win and opt.vbs_off:
            code, out = dst.agent_exec(vmid, netkeep.ps_command(VBS_OFF_PS), timeout=60, with_code=True)
            ev.log("Memory Integrity / VBS turned off (takes effect at the next restart)" if "VBSOFF" in out
                   else f"Turning off VBS failed: {out.strip()[-160:]}", "ok" if "VBSOFF" in out else "warn")

        if need_drivers:
            desc = re.sub(rf"\n?{MARKER}=\S*", "", str(after.get("description", ""))).strip()
            try:
                dst.set_config(vmid, description=(desc + "\nOptimized by Ferry").strip())
            except Exception as e:  # noqa: BLE001
                ev.log(f"Couldn't update the VM's notes ({e}); everything else is done", "warn")
        net = rep.get("network_restored") or {}
        if any(str(b).startswith(("FAIL", "NOTFOUND")) for b in net.get("problems", [])):
            rep["result"] = "success with warnings"     # the VM works, but its IP settings need attention (audit M9)
            rep["warning"] = ("The network settings weren't all put back: use 'Put the network settings back…' or "
                              "enter them by hand: " + netkeep.describe(saved_net))
        else:
            rep["result"] = "success"
        save()
        return rep
    except Exception as e:  # noqa: BLE001
        rep["error"] = str(e)
        save()
        raise
    finally:
        rep["log"] = str(path)
        rep["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save()
        rep["report"] = write_report(rep, path)


def write_report(rep: dict, log_path) -> str:
    """The run's report as a web page beside its log. Returns the path ('' if it couldn't be written)."""
    from .report import fix_html

    try:
        out = log_path.with_suffix(".html")
        out.write_text(fix_html(rep), encoding="utf-8")
        return str(out)
    except OSError:
        return ""


def dry_run(dst, vmid: int, opt: FixOptions, ev: Events | None = None, expected: dict | None = None) -> dict:
    """Everything a real run checks, without changing anything: the VM is not shut down, nothing is written to
    Proxmox and nothing is saved to the Optimize log. Reads the configuration, asks the guest agent the same
    read-only questions, works out the new configuration and checks it."""
    ev = ev or Events()
    before = dst.config(vmid)
    st = dst.status(vmid)
    running = st == "running"
    kind = os_kind(str(before.get("ostype", "")))
    win, linux = kind == "Windows", str(before.get("ostype", "")) == "l26"
    need = bool(opt.fixes & DRIVER_FIXES)
    rep = {"vm": str(before.get("name") or vmid), "vmid": vmid, "node": dst.node, "cluster": _cluster_id(dst),
           "started": time.strftime("%Y-%m-%d %H:%M:%S"), "fixes": sorted(opt.fixes), "before": before,
           "dry_run": True, "problems": [], "activity": []}
    ev = Recorder(ev, rep["activity"])
    bad = rep["problems"].append
    ev.stage("Dry run: reading the VM")
    if expected is not None and drift(expected, before):
        bad("The configuration changed since the preview (" + ", ".join(drift(expected, before)[:6]) + "): click "
            "'Check again' first")
    agent = running and _agent_on(before) and dst.agent_ping(vmid)
    ev.log(f"VM is {st}; guest agent {'answers' if agent else 'does not answer'}")
    if need:
        ev.stage("Dry run: checking the VirtIO drivers inside the guest (read-only)")
        if not (win or linux):
            bad("Disk and network changes are only for Windows 10/11, Server 2016 or newer, and Linux 2.6 or newer")
        elif not running:
            bad("The VM is off: Ferry checks the drivers inside the running guest before it switches anything")
        elif not agent:
            bad("The guest agent doesn't answer, so the drivers can't be checked")
        else:
            try:
                ok, detail = (drivers_installed(dst, vmid, boot_disk="disks" in opt.fixes, net="nics" in opt.fixes)
                              if win else
                              linuxopt.drivers_ready(dst, vmid, disks="disks" in opt.fixes, nics="nics" in opt.fixes))
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"The driver check didn't answer ({e})"
            ev.log(detail, "ok" if ok else "warn")
            if not ok:
                bad(detail)
    if win and need and "nics" in opt.fixes and opt.keep_ip and agent:
        ev.stage("Dry run: reading the network settings inside Windows (read-only)")
        try:
            _, out = dst.agent_exec(vmid, netkeep.ps_command(netkeep.CAPTURE_PS), timeout=120, with_code=True)
            rep["network"] = netkeep.parse_capture(out)
            ev.log(f"Would save and put back: {netkeep.describe(rep['network'])}", "ok")
        except Exception as e:  # noqa: BLE001
            bad(f"The network settings couldn't be read inside Windows ({e}): a static IP would not be kept")
    ev.stage("Dry run: working out the new configuration")
    try:
        sets, deletes = plan(before, opt)
    except ValueError as e:
        sets, deletes = {}, []
        bad(str(e))
    rep["changes"] = preview(before, opt) if not rep["problems"] or sets or deletes else []
    rep["steps"] = steps(before, opt, running)
    if sets or deletes:
        after = simulate(before, sets, deletes)
        rep["after"] = after
        for p in verify(before, after):
            bad("The new configuration wouldn't check out: " + p)
        for line in rep["changes"]:
            ev.log(line)
    if opt.backup_storage:
        try:
            names = [n for n, _ in dst.backup_storages()]
        except Exception:  # noqa: BLE001
            names = [opt.backup_storage]
        if opt.backup_storage not in names:
            bad(f"The backup storage {opt.backup_storage} isn't available on {dst.node}")
    n = len(rep["problems"])
    if not (sets or deletes) and not n:
        rep["result"] = "dry run: nothing to change"
    elif n:
        rep["result"] = f"dry run: {n} thing{'s' if n != 1 else ''} would stop the run"
    else:
        rep["result"] = "dry run: ready"
    ev.log(rep["result"].capitalize(), "ok" if not n else "warn")
    rep["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return rep


# ------------------------------------------------------------------ reports and the queue
def latest_report(vmid: int) -> tuple[dict | None, str]:
    """(the newest Optimize log of this VM, the path of its report page or '')."""
    d = data_dir() / "optimize"
    for f in sorted(d.glob(f"*-vm{vmid}.json"), reverse=True):
        try:
            rep = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        html = f.with_suffix(".html")
        return rep, (str(html) if html.exists() else "")
    return None, ""


def queue_entry(fix_ids: list[str], info: dict, backup_storage: str | None, keep_ip: bool = True,
                tweaks: bool = True) -> dict:
    """What the 'Fix all' queue does with one VM: the changes that are ticked by default in 'Fix this VM', and only
    when everything they need is proven now. Returns {"opt": FixOptions | None, "lines": [...], "skip": reason}.
    Optional changes (CPU type, sockets) and the driver step are never done by the queue."""
    from .audit import FIXES

    fixes = {f for f in fix_ids if FIXES.get(f, ("", False))[1]}
    if not info.get("temp_disk"):
        fixes.discard("tempdisk")
    if not fixes:
        return {"opt": None, "lines": [], "skip": "only optional changes (CPU type, sockets): decide those in Fix this VM"}
    ok, detail = driver_proof(info, fixes)
    if ok is None:
        why = ("the VM is off" if info.get("status") != "running" else "the guest agent doesn't answer")
        return {"opt": None, "lines": [], "skip": f"the drivers can't be checked ({why}): do step 1 in Fix this VM first"}
    if not ok:
        return {"opt": None, "lines": [], "skip": detail[:200] + (": do step 1 in Fix this VM first"
                                                                  if info.get("os") == "Windows" else "")}
    if info.get("network_retry"):
        return {"opt": None, "lines": [], "skip": "an earlier run left network settings to put back: open Fix this VM"}
    opt = FixOptions(fixes=fixes, backup_storage=backup_storage, keep_ip=keep_ip,
                     tweaks=tweaks and info.get("os") == "Windows")
    try:
        lines = preview(info["cfg"], opt)
    except ValueError as e:
        return {"opt": None, "lines": [], "skip": str(e)}
    if not lines:
        return {"opt": None, "lines": [], "skip": "nothing to change"}
    return {"opt": opt, "lines": lines, "skip": ""}


def write_queue_report(reps: list[dict], cluster: str = "") -> str:
    from .report import queue_html

    d = data_dir() / "optimize"
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        out = d / f"{time.strftime('%Y%m%dT%H%M%S')}-queue.html"
        out.write_text(queue_html(reps, cluster), encoding="utf-8")
        return str(out)
    except OSError:
        return ""
