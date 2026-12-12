"""1.0 alpha 2: the audit's leftovers, Linux guests, dry run, reports and the fix queue."""
import copy
import json
import re

import pytest

from ferry import fixer, linuxopt, netkeep, report
from ferry.audit import BAD, OK, WARN, audit_vm
from ferry.events import Events
from test_v011 import WIN_CFG, FakePVE, opts

LNX_CFG = {
    "name": "koha", "ostype": "l26", "sockets": 1, "cores": 4, "memory": 8192, "cpu": "x86-64-v2-AES",
    "scsihw": "lsi", "boot": "order=ide0;net0", "ide0": "NAS2:140/vm-140-disk-0.qcow2,size=80G",
    "sata1": "NAS2:140/vm-140-disk-1.qcow2,size=200G", "net0": "e1000=BC:24:11:00:00:40,bridge=vmbr0",
    "agent": "enabled=1",
}
PROBE_OK = "FERRYLNX kernel=6.1.0-18-amd64 scsi=initramfs net=yes fstab=0"


class LinuxPVE(FakePVE):
    def __init__(self, cfg, probe=PROBE_OK, **kw):
        super().__init__(cfg, **kw)
        self.probe = probe

    def agent_exec(self, vmid, command, timeout=120, with_code=False):
        self.ran.append(command)
        if command[0] != "/bin/sh":
            raise AssertionError("a Windows command was sent to a Linux guest: " + command[0])
        if isinstance(self.probe, Exception):
            raise self.probe
        return (0, self.probe) if with_code else self.probe

    def backup_storages(self):
        return [("PBS", "pbs")]

    def pending(self, vmid):
        return []


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(fixer.time, "sleep", lambda s: None)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))


def st(a, setting):
    return next(f.status for f in a.findings if f.setting == setting)


# ---------------------------------------------------------------- audit: every red verdict has a fix (M7)
def test_cache_unsafe_and_discard_have_their_own_fix():
    cfg = dict(WIN_CFG, scsi0="NAS2:1/vm-1-disk-0.qcow2,cache=unsafe,size=60G", cpu="x86-64-v2-AES", sockets=1)
    for k in ("sata0", "sata1", "scsi30", "ide2"):
        cfg.pop(k)
    cfg.update(net0="virtio=BC:24:11:AA:BB:CC,bridge=vmbr0", description="")
    a = audit_vm("pve3", 1, "running", cfg, 48)
    assert st(a, "Disk scsi0 cache") == BAD and a.verdict == "Needs work"
    assert a.fixes == ["cache", "discard"]
    sets, deletes = fixer.plan(cfg, opts(fixes={"cache", "discard"}))
    assert sets == {"scsi0": "NAS2:1/vm-1-disk-0.qcow2,size=60G,cache=none,discard=on"} and not deletes
    # one of the two only
    assert fixer.plan(cfg, opts(fixes={"cache"}))[0] == {"scsi0": "NAS2:1/vm-1-disk-0.qcow2,size=60G,cache=none"}


def test_cache_fix_follows_a_disk_that_moves_and_scsi_disks_get_their_options():
    cfg = dict(WIN_CFG, sata1="NAS2:134/vm-134-disk-1.qcow2,cache=unsafe,size=20G", scsi2="NAS2:134/vm-134-disk-9.qcow2,size=5G")
    sets, deletes = fixer.plan(cfg, opts(fixes={"disks", "cache"}))
    assert sets["scsi1"].startswith("NAS2:134/vm-134-disk-1.qcow2,") and "cache=none" in sets["scsi1"] \
        and "unsafe" not in sets["scsi1"]
    # a disk that was on SCSI already gets discard, SSD and its own IO thread with the new controller (M8)
    assert sets["scsi2"] == "NAS2:134/vm-134-disk-9.qcow2,size=5G,discard=on,ssd=1,iothread=1"
    assert "scsi30" not in sets and set(deletes) == {"sata0", "sata1"}


def test_small_vms_on_small_hosts_are_not_flagged_and_dotted_storage_names_read_right():
    cfg = dict(LNX_CFG, cores=1, scsihw="virtio-scsi-single", scsi0="my.store:vm-100-disk-0,size=32G")
    for k in ("ide0", "sata1"):
        cfg.pop(k)
    a = audit_vm("pve1", 100, "running", cfg, 1)
    assert st(a, "vCPUs") == OK
    assert next(f.now for f in a.findings if f.setting == "Disk scsi0") == "SCSI, 32G, my.store, virtio-scsi-single"
    assert st(audit_vm("pve1", 100, "running", dict(cfg, cores=3), 4), "vCPUs") == OK
    assert st(audit_vm("pve1", 100, "running", dict(cfg, cores=40), 48), "vCPUs") == WARN


# ---------------------------------------------------------------- Linux guests
def test_linux_ide_and_e1000_now_have_a_fix_but_a_2_4_kernel_does_not():
    a = audit_vm("pve3", 140, "running", LNX_CFG, 48)
    assert a.verdict == "Needs work" and a.fixes[:2] == ["disks", "nics"]
    old = audit_vm("pve3", 140, "running", dict(LNX_CFG, ostype="l24"), 48)
    assert "disks" not in old.fixes and "nics" not in old.fixes


@pytest.mark.parametrize("probe, disks, nics, ok, word", [
    (PROBE_OK, True, True, True, "in the start-up image"),
    ("FERRYLNX kernel=5.14.0-70.el9 scsi=missing net=yes fstab=0", True, True, False, "dracut"),
    ("FERRYLNX kernel=5.14.0-70.el9 scsi=missing net=yes fstab=0", False, True, True, "virtio_net"),
    ("FERRYLNX kernel=2.6.18 scsi=unknown net=yes fstab=0", True, False, False, "can't prove"),
    ("FERRYLNX kernel=6.1 scsi=builtin net=no fstab=0", True, True, False, "virtio_net"),
    ("FERRYLNX kernel=6.1 scsi=builtin net=yes fstab=2", True, True, False, "/etc/fstab"),
])
def test_linux_proof_only_asks_for_what_the_change_needs(probe, disks, nics, ok, word):
    got, detail = linuxopt.parse_probe(probe, disks, nics)
    assert got is ok and word in detail


def test_linux_probe_is_read_only():
    sh = linuxopt.PROBE_SH
    for bad in ("rm ", "dracut", "update-initramfs", " > /", ">>", "mkinitrd", "sed -i", "tee "):
        assert bad not in sh
    import shutil
    import subprocess

    if shutil.which("sh"):
        subprocess.run(["sh", "-n", "-c", sh], check=True)          # it parses


def test_linux_switch_runs_with_proof_and_never_sends_powershell():
    pve = LinuxPVE(LNX_CFG)
    rep = fixer.apply_fixes(pve, 140, opts(fixes={"disks", "nics"}), Events())
    assert rep["result"] == "success"
    assert pve.cfg["scsihw"] == "virtio-scsi-single" and pve.cfg["scsi0"].startswith("NAS2:140/vm-140-disk-0.qcow2")
    assert pve.cfg["net0"].startswith("virtio=BC:24:11:00:00:40") and "ide0" not in pve.cfg
    assert pve.cfg["boot"] == "order=scsi0;net0" and not pve.freed
    assert all(c[0] == "/bin/sh" for c in pve.ran)


@pytest.mark.parametrize("probe", ["FERRYLNX kernel=5.14 scsi=missing net=yes fstab=0", RuntimeError("guest-exec disabled")])
def test_linux_without_proof_is_not_touched(probe):
    pve = LinuxPVE(LNX_CFG, probe=probe)
    with pytest.raises(RuntimeError) as e:
        fixer.apply_fixes(pve, 140, opts(fixes={"disks"}), Events())
    assert pve.calls == [] and pve.state == "running"
    assert "dracut" in str(e.value) or "guest-exec" in str(e.value)


def test_linux_that_does_not_come_back_is_rolled_back():
    pve = LinuxPVE(LNX_CFG)
    real = pve.start

    def start(vmid):
        real(vmid)
        pve.boots = "ide0" in pve.cfg          # boots only from the old layout
    pve.start = start
    with pytest.raises(RuntimeError, match="guest didn't come back"):
        fixer.apply_fixes(pve, 140, opts(fixes={"disks", "nics"}, boot_timeout=0), Events())
    assert {k: pve.cfg[k] for k in LNX_CFG} == LNX_CFG and not pve.freed


# ---------------------------------------------------------------- proof matches the chosen change (L11)
def test_network_only_change_does_not_need_the_disk_driver():
    facts = {"vioscsi": False, "netkvm": True, "start": -1}
    assert fixer.driver_proof({"driver_facts": facts}, {"nics"})[0] is True
    assert fixer.driver_proof({"driver_facts": facts}, {"disks"})[0] is False
    assert fixer.driver_proof({"driver_facts": facts}, {"agent", "cpu"}) == (True, "")
    assert fixer.driver_proof({}, {"disks"})[0] is None


def test_losing_one_of_two_cards_with_the_same_mac_is_caught():
    before = dict(WIN_CFG, net1="e1000e=BC:24:11:AA:BB:CC,bridge=vmbr1")
    after = dict(before)
    after.pop("net1")
    assert any("MAC" in p for p in fixer.verify(before, after))
    assert not fixer.verify(before, dict(before))


# ---------------------------------------------------------------- network restore gaps (M9)
def test_ipv6_fixed_address_beside_ipv4_dhcp_is_kept():
    out = ('FERRYNET=[{"mac":"BC-24-11-AA-BB-CC","alias":"Ethernet","pnp":"PCI\\\\VEN_8086&DEV_10D3\\\\3&1","dhcp":"Enabled",'
           '"addresses":[{"ip":"2001:db8::10","prefix":64,"family":"IPv6"}],"gateways":["2001:db8::1"],"dns4":[],'
           '"dns6":["2001:db8::53"],"category":"Private"}]')
    saved = netkeep.parse_capture(out)
    assert saved[0]["pnp"].startswith("PCI\\VEN_8086")
    assert netkeep.static_adapters(saved) == saved                       # was dropped as "DHCP" before
    assert "IPv4 by DHCP" in netkeep.describe(saved) and "2001:db8::10/64" in netkeep.describe(saved)
    # the registry check is about IPv4 only: nothing to miss here
    assert netkeep.missing_settings(saved, 'FERRYCHK=[{"mac":"BC-24-11-AA-BB-CC","dhcp":1,"ips":[]}]') == []
    plain = [dict(saved[0], addresses=[], dhcp="Enabled")]
    assert netkeep.static_adapters(plain) == [] and netkeep.describe(plain) == "Ethernet: DHCP"


def test_only_the_saved_cards_leftovers_are_removed_and_scripts_stay_balanced():
    ps = netkeep.REAPPLY_PS
    assert "$old -notcontains $g.InstanceId" in ps and "pnp = [string]$a.PnPDeviceID" in netkeep.CAPTURE_PS
    assert "$v6only" in ps
    for script in (netkeep.CAPTURE_PS, ps, netkeep.VERIFY_PS):
        for a, b in ("{}", "()", "[]"):
            assert script.count(a) == script.count(b)
        assert script.count("'") % 2 == 0 and script.count('"') % 2 == 0


# ---------------------------------------------------------------- dry run
def test_dry_run_changes_nothing_and_says_what_would_happen():
    pve = FakePVE(WIN_CFG)
    pve.backup_storages = lambda: [("PBS", "pbs")]
    rep = fixer.dry_run(pve, 134, opts(fixes={"disks", "nics", "tempdisk"}, backup_storage="PBS"), Events())
    assert pve.calls == [] and pve.state == "running" and pve.cfg == WIN_CFG
    assert rep["result"] == "dry run: ready" and rep["dry_run"] and not rep["problems"]
    assert rep["after"]["scsi0"].startswith("NAS2:134/vm-134-disk-0.qcow2") and "sata0" not in rep["after"]
    assert "scsi30" not in rep["after"] and not any(k.startswith("unused") for k in rep["after"])
    assert rep["network"][0]["addresses"][0]["ip"] == "172.16.0.90"
    assert rep["steps"][0].startswith("Check inside the running Windows") and any("Back up to PBS" in s for s in rep["steps"])
    # nothing lands in the Optimize log, so a dry run can never be mistaken for saved network settings
    assert fixer.saved_network(134) is None and fixer.latest_report(134) == (None, "")


def test_dry_run_lists_everything_that_would_stop_a_real_run():
    pve = FakePVE(WIN_CFG, drivers=False)
    pve.backup_storages = lambda: [("PBS", "pbs")]
    rep = fixer.dry_run(pve, 134, opts(fixes={"disks"}, backup_storage="gone"), Events(), expected=dict(WIN_CFG, cores=8))
    assert rep["result"] == "dry run: 3 things would stop the run"
    text = " | ".join(rep["problems"])
    assert "changed since the preview (cores)" in text and "missing driver" in text and "gone isn't available" in text
    assert pve.calls == []
    off = fixer.dry_run(FakePVE(WIN_CFG, status="stopped"), 134, opts(fixes={"nics"}), Events())
    assert "The VM is off" in off["problems"][0]


def test_simulated_config_matches_what_proxmox_ends_up_with():
    pve = FakePVE(WIN_CFG)
    o = opts(fixes={"disks", "nics", "tempdisk"})
    sets, deletes = fixer.plan(WIN_CFG, o)
    sim = fixer.simulate(WIN_CFG, sets, deletes)
    fixer.apply_fixes(pve, 134, o, Events())
    real = {k: v for k, v in pve.cfg.items() if k != "description"}
    assert {k: str(v) for k, v in sim.items() if k != "description"} == {k: str(v) for k, v in real.items()}
    # a disk that is only detached shows up as unused in the simulation too
    assert fixer.simulate({"sata0": "s:vm-1-disk-0,size=1G"}, {}, ["sata0"]) == {"unused0": "s:vm-1-disk-0"}


# ---------------------------------------------------------------- reports
def test_every_run_leaves_a_report_page_with_escaped_text():
    cfg = dict(WIN_CFG, name="<script>alert(1)</script>", cipassword="hunter2")
    pve = FakePVE(cfg)
    rep = fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics", "tempdisk"}, backup_storage="PBS"), Events())
    html = open(rep["report"], encoding="utf-8").read()
    assert "<script>alert" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "hunter2" not in html and "(hidden)" in html
    assert "Settings changed" in html and "PBS:backup/vm/134" in html and "Activity" in html
    assert "172.16.0.90/24" in html and rep["finished"] >= rep["started"]
    saved, path = fixer.latest_report(134)
    assert saved["result"] == "success" and path == rep["report"] and saved["activity"]


def test_a_failed_run_has_a_report_too():
    pve = FakePVE(WIN_CFG, drivers=False)
    with pytest.raises(RuntimeError):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks"}), Events())
    rep, path = fixer.latest_report(134)
    assert rep["result"] == "failed" and "missing driver" in rep["error"]
    assert "missing driver" in open(path, encoding="utf-8").read()


def test_report_changes_and_queue_page():
    assert report.config_changes({"a": 1, "b": 2, "digest": "x", "c": 3}, {"a": 1, "b": 5, "digest": "y", "d": 4}) == \
        [("b", "2", "5"), ("c", "3", "(removed)"), ("d", "(not set)", "4")]
    reps = [{"vm": "a&b", "vmid": 1, "node": "pve1", "result": "success", "before": {"x": 1}, "after": {"x": 2}},
            {"vm": "c", "vmid": 2, "node": "pve2", "result": "failed", "error": "no <drivers>"}]
    html = report.queue_html(reps, "172.16.0.44")
    assert "1 of 2 VMs done" in html and "a&amp;b" in html and "no &lt;drivers&gt;" in html
    dry = report.fix_html({"vm": "v", "vmid": 3, "node": "n", "dry_run": True, "result": "dry run: ready",
                           "before": {"x": 1}, "after": {"x": 2}, "steps": ["one"]})
    assert "Dry run: nothing was changed" in dry and "Would become" in dry


# ---------------------------------------------------------------- the queue's rules for one VM
def _info(cfg, **kw):
    base = {"cfg": cfg, "status": "running", "agent": True, "os": "Windows", "temp_disk": True, "network_retry": None,
            "driver_facts": {"vioscsi": True, "netkvm": True, "start": 0}}
    base.update(kw)
    return base


def test_queue_takes_only_default_changes_with_proof():
    e = fixer.queue_entry(["disks", "nics", "agent", "tempdisk", "cpu", "sockets", "numa"], _info(WIN_CFG), "PBS")
    assert e["opt"].fixes == {"disks", "nics", "agent", "tempdisk"} and e["opt"].backup_storage == "PBS" and e["lines"]
    assert not e["skip"]
    # no proof, no change
    for info, word in ((_info(WIN_CFG, driver_facts=None, agent=False), "guest agent doesn't answer"),
                       (_info(WIN_CFG, driver_facts=None, status="stopped"), "the VM is off"),
                       (_info(WIN_CFG, driver_facts={"vioscsi": False, "netkvm": True, "start": -1}), "missing driver"),
                       (_info(WIN_CFG, network_retry=[{"mac": "x"}]), "network settings to put back")):
        e = fixer.queue_entry(["disks", "nics"], info, None)
        assert e["opt"] is None and word in e["skip"]
    assert "optional" in fixer.queue_entry(["cpu", "sockets", "numa"], _info(WIN_CFG), None)["skip"]


def test_queue_leaves_a_user_disk_at_scsi30_alone():
    cfg = dict(WIN_CFG, description="notes")            # no marker: scsi30 is the user's disk
    e = fixer.queue_entry(["disks", "tempdisk"], _info(cfg, temp_disk=False), None)
    assert "tempdisk" not in e["opt"].fixes and not any("scsi30" in ln for ln in e["lines"])


# ---------------------------------------------------------------- batch identity (M11)
def test_shared_names_are_refused_and_cloned_macs_warned():
    from ferry.models import Firmware, Nic, OSFamily, VMSpec
    from ferry.preflight import FAIL, identity_checks

    def vm(name, mac):
        return VMSpec(name, "vmware", 2, 1, 1024, Firmware.BIOS, OSFamily.LINUX, "otherLinux", "off", False,
                      nics=[Nic("n", mac, "VM Network")])
    a, a2, b, c = vm("web", "00:50:56:aa:00:01"), vm("web", "00:50:56:aa:00:02"), vm("db", "00:50:56:AA:00:09"), \
        vm("db-clone", "00:50:56:aa:00:09")
    twice, checks = identity_checks([a, b, c], [a, a2, b, c], keep_mac=True)
    assert twice == {"web"} and checks[0].status == FAIL and "2 VMs on the source are called 'web'" in checks[0].detail
    assert "db, db-clone" in checks[1].detail
    assert identity_checks([b, c], [a, b, c], keep_mac=False) == (set(), [])
