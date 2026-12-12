"""v0.11.0: read-only audit of existing Proxmox VMs, safe defaults for new migrations."""

import json
from pathlib import Path

import pytest

from ferry.audit import BAD, INFO, OK, WARN, audit_cluster, audit_vm, export_rows
from ferry.migrate import overcommit_check
from ferry.naming import cpu_topology

FIX = json.loads((Path(__file__).parent / "audit_fixture.json").read_text())   # real configs from a 4-node cluster


@pytest.fixture(scope="module")
def audited():
    audits, load = audit_cluster(FIX["vms"], FIX["nodes"])
    return {a.vmid: a for a in audits}, audits, load


def status(a, setting):
    return next(f.status for f in a.findings if f.setting == setting)


def test_ide_disks_e1000_and_oversized_multisocket(audited):
    by, _, _ = audited
    a = by[121]                                           # 4 sockets x 6 cores on a 24-thread host, IDE, e1000
    assert a.verdict == "Needs work" and a.os == "Windows"
    assert status(a, "Disk ide0") == BAD and status(a, "Disk ide1") == BAD
    assert status(a, "Network net0") == WARN
    assert status(a, "Sockets / NUMA") == WARN and status(a, "vCPUs") == WARN
    assert a.fixes == ["disks", "nics", "agent", "sockets", "numa"]


def test_missing_cpu_type_is_kvm64(audited):
    by, _, _ = audited
    assert status(by[119], "CPU type") == BAD                       # Windows, cpu not set
    assert status(by[101], "CPU type") == BAD and by[101].fixes == ["agent", "cpu", "sockets", "numa"]   # Linux: VirtIO disks here already


def test_host_cpu_on_mixed_cluster_and_viommu(audited):
    by, _, _ = audited
    assert status(by[117], "CPU type") == WARN                      # 'host' while nodes have different CPU models
    assert status(by[117], "Virtual IOMMU") == WARN


def test_virtio_blk_with_writeback_is_fast_but_noted(audited):
    by, _, _ = audited
    a = by[104]
    assert status(a, "Disk virtio1") == OK and status(a, "Disk virtio1 cache") == INFO
    assert "disks" not in a.fixes


def test_legacy_windows_is_left_alone(audited):
    by, _, _ = audited
    a = by[114]                                                     # XP / 2003, IDE + rtl8139
    assert a.verdict == "Legacy, no change" and a.fixes == []
    assert all(f.status in (OK, INFO) for f in a.findings)


def test_empty_vm_and_ordering(audited):
    by, audits, load = audited
    assert by[207].verdict == "No disks"
    kinds = [a.os for a in audits]
    assert kinds.index("Linux") > max(i for i, k in enumerate(kinds) if k == "Windows")
    assert load["pve3"][1] == 24


def test_export_rows(audited):
    _, audits, load = audited
    summ, det, host = export_rows(audits, load)
    assert summ[0][0] == "Node" and len(summ) == len(audits) + 1
    assert any(r[3] == "Disk ide0" and r[4] == "problem" for r in det)
    assert host[0][0] == "Node" and {r[0] for r in host[1:]} == set(load)


def test_template_vms_are_skipped():
    cfg = {"name": "tpl", "template": 1, "ostype": "win10", "scsi0": "x:vm-1-disk-0,size=1G"}
    audits, _ = audit_cluster([{"node": "n", "vmid": 1, "status": "stopped", "cfg": cfg}], {"n": {"cpus": 8}})
    assert audits == []


def test_more_vcpus_than_threads_is_a_problem():
    cfg = {"ostype": "win10", "sockets": 1, "cores": 32, "cpu": "x86-64-v2-AES", "scsihw": "virtio-scsi-single",
           "scsi0": "x:vm-1-disk-0,iothread=1,discard=on,size=1G", "net0": "virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0,queues=8",
           "agent": "enabled=1"}
    a = audit_vm("n", 1, "running", cfg, node_threads=24, mixed_cpus=False)
    assert status(a, "vCPUs") == BAD and a.verdict == "Needs work"
    a = audit_vm("n", 1, "running", dict(cfg, cores=8), node_threads=24, mixed_cpus=False)
    assert a.verdict == "Good" and a.fixes == []


def test_one_socket_by_default():
    assert cpu_topology(24, 6) == (1, 24)
    assert cpu_topology(24, 6, keep=True) == (4, 6)


def test_overcommit_check():
    assert overcommit_check(10, 4, 24, "pve1").status == "ok"
    c = overcommit_check(44, 4, 24, "pve3")
    assert c.status == "warn" and "48 on 24 threads (2.0×)" in c.detail
    assert overcommit_check(70, 4, 24, "pve3").status == "fail"


def test_create_vm_numa_only_with_sockets():
    from ferry.connectors.proxmox import ProxmoxConnector
    from ferry.models import Disk, Firmware, OSFamily, VMSpec

    posted = []

    class Api:
        def nodes(self, n):
            return self

        @property
        def qemu(self):
            return self

        def post(self, **kw):
            posted.append(kw)

    c = ProxmoxConnector.__new__(ProxmoxConnector)
    c.api, c.node = Api(), "pve4"
    c.wait_unlocked = lambda vmid: None
    spec = VMSpec("v", "vmware", 8, 4, 4096, Firmware.BIOS, OSFamily.LINUX, "ubuntu64Guest", "off", False,
                  [Disk("d", 1 << 30, 1 << 30, "x")])
    c.create_vm(100, spec, "s", "vmbr0", "virtio", False)
    c.create_vm(101, spec, "s", "vmbr0", "virtio", False, keep_sockets=True)
    assert (posted[0]["sockets"], posted[0]["cores"], "numa" in posted[0]) == (1, 8, False)
    assert (posted[1]["sockets"], posted[1]["cores"], posted[1]["numa"]) == (2, 4, 1)


def test_prefs_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    from ferry import prefs

    assert prefs.get("disk_format", "x") == "x"
    prefs.put("disk_format", "raw")
    assert prefs.get("disk_format") == "raw"
    (tmp_path / "ferry" / "prefs.json").write_text("not json")
    assert prefs.get("disk_format", "d") == "d"                    # a broken file never breaks the app
    prefs.put("disk_format", None)
    assert prefs.get("disk_format", "d") is None


# ====================================================================== 0.11.1: the fix engine
import copy  # noqa: E402

from ferry import fixer, netkeep  # noqa: E402
from ferry.events import Events  # noqa: E402

WIN_CFG = {
    "name": "clone", "ostype": "win10", "sockets": 2, "cores": 2, "memory": 4096, "cpu": "kvm64",
    "scsihw": "virtio-scsi-single", "boot": "order=sata0;ide2;net0",
    "sata0": "NAS2:134/vm-134-disk-0.qcow2,size=60G", "sata1": "NAS2:134/vm-134-disk-1.qcow2,cache=writeback,size=20G",
    "ide2": "NAS2-ISO:iso/virtio-win.iso,media=cdrom", "scsi30": "NAS2:134/vm-134-disk-2.qcow2,iothread=1,size=1G",
    "net0": "e1000e=BC:24:11:AA:BB:CC,bridge=vmbr0", "description": "x\nferry-virtio-temp=scsi30;cd=ide2",
    "agent": "enabled=1",
}


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(fixer.time, "sleep", lambda s: None)


class FakePVE:
    """Just enough Proxmox: sets first, then deletes; a detached disk that nothing else uses becomes unusedN;
    deleting an unused entry frees the volume unless it is still attached (Proxmox's own guard)."""

    def __init__(self, cfg, status="running", agent=True, drivers=True, boots=True, refuse=None, net_out=None):
        self.cfg, self.state, self.agent, self.drivers, self.boots = copy.deepcopy(cfg), status, agent, drivers, boots
        self.refuse, self.freed, self.calls, self.node = refuse, [], [], "pve3"
        self.net_out = net_out
        self.ran = []

    def config(self, vmid):
        return copy.deepcopy(self.cfg)

    def status(self, vmid):
        return self.state

    def agent_ping(self, vmid):
        return self.state == "running" and self.agent and self.boots

    def _vols(self, skip=None):
        return {str(v).split(",")[0] for k, v in self.cfg.items() if k != skip and k[:4] in ("ide", "sata", "scsi", "virt")
                and "media=cdrom" not in str(v)}

    def set_config(self, vmid, delete=None, **kw):
        self.calls.append((dict(kw), delete))
        if self.refuse and self.refuse(kw, delete):
            raise RuntimeError("refused")
        for k, v in kw.items():
            self.cfg[k] = v
        for k in (delete or "").split(","):
            if not k:
                continue
            val = str(self.cfg.pop(k, ""))
            vol = val.split(",")[0]
            if k.startswith("unused"):
                if vol not in self._vols():
                    self.freed.append(vol)
            elif "media=cdrom" not in val and vol and vol not in self._vols():
                n = 0
                while f"unused{n}" in self.cfg:
                    n += 1
                self.cfg[f"unused{n}"] = vol

    def shutdown(self, vmid, timeout=300):
        self.state = "stopped"

    def start(self, vmid):
        self.state = "running"

    def stop(self, vmid):
        self.state = "stopped"

    def backup(self, vmid, storage, ev=None):
        assert self.state == "stopped"
        return f"{storage}:backup/vm/{vmid}/2026-12-11T10:00:00Z"

    def agent_exec(self, vmid, command, timeout=120, with_code=False):
        self.ran.append(command)
        script = command[-1]
        if command[0] == "pnputil.exe":
            out = "vioscsi.inf netkvm.inf" if self.drivers else "other.inf"
        else:
            import base64
            text = base64.b64decode(script).decode("utf-16-le")
            if "FERRYDRV" in text:
                state = self.drivers if isinstance(self.drivers, str) else ("ok" if self.drivers else "none")
                out = {"ok": "FERRYDRV vioscsi_inf=True netkvm_inf=True vioscsi_start=0",
                       "staged": "FERRYDRV vioscsi_inf=True netkvm_inf=True vioscsi_start=-1",
                       "none": "FERRYDRV vioscsi_inf=False netkvm_inf=False vioscsi_start=-1"}[state]
            elif "FERRYNET=" in text:
                out = self.net_out or 'FERRYNET=[{"mac":"BC-24-11-AA-BB-CC","alias":"Ethernet","dhcp":"Disabled",' \
                                      '"addresses":[{"ip":"172.16.0.90","prefix":24,"family":"IPv4"}],' \
                                      '"gateways":["172.16.0.1"],"dns4":["172.16.0.10"],"dns6":[],"category":"Private"}]'
            elif "ConvertFrom-Json" in text:
                out = "GHOST_REMOVED Intel(R) 82574L\nOK BC-24-11-AA-BB-CC 172.16.0.90/24"
            else:
                out = "ok"
        return (0, out) if with_code else out


def opts(**kw):
    kw.setdefault("tweaks", False)
    return fixer.FixOptions(**kw)


def test_switch_attaches_before_detaching_and_keeps_every_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    rep = fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics", "tempdisk"}), Events())
    c = pve.cfg
    assert rep["result"] == "success"
    assert c["scsi0"].startswith("NAS2:134/vm-134-disk-0.qcow2") and "iothread=1" in c["scsi0"]
    assert c["scsi1"].startswith("NAS2:134/vm-134-disk-1.qcow2") and "cache=writeback" in c["scsi1"]
    assert "sata0" not in c and "sata1" not in c and not any(k.startswith("unused") for k in c)
    assert c["net0"].startswith("virtio=BC:24:11:AA:BB:CC") and "queues=4" in c["net0"]
    assert c["boot"] == "order=scsi0;ide2;net0" and c["ide2"] == "none,media=cdrom"
    assert pve.freed == ["NAS2:134/vm-134-disk-2.qcow2"]          # only Ferry's temporary disk is ever deleted
    first_set, first_del = pve.calls[0]
    assert first_del is None and "scsi0" in first_set                # attach first …
    assert pve.calls[1][0] == {} and "sata0" in pve.calls[1][1]      # … detach second
    assert "ferry-virtio-temp" not in c["description"] and pve.state == "running"
    assert rep["network"][0]["addresses"][0]["ip"] == "172.16.0.90"
    assert any("ConvertFrom-Json" in __import__("base64").b64decode(r[-1]).decode("utf-16-le") for r in pve.ran[1:])


def test_refused_change_leaves_the_vm_as_it_was(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG, refuse=lambda kw, d: "scsi0" in kw)
    with pytest.raises(RuntimeError, match="refused"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}), Events())
    for k in ("sata0", "sata1", "net0", "boot"):
        assert pve.cfg[k] == WIN_CFG[k]
    assert pve.freed == [] and pve.state == "running"


def test_no_boot_means_exact_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    t = iter(range(0, 10_000, 10))
    monkeypatch.setattr(fixer.time, "time", lambda: next(t))
    pve = FakePVE(WIN_CFG)
    orig_start = pve.start

    def start_broken(vmid):
        orig_start(vmid)
        pve.boots = "scsi0" not in pve.cfg                       # Windows only boots on the old SATA layout
    pve.start = start_broken
    with pytest.raises(RuntimeError, match="didn't come back"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics", "tempdisk"}, boot_timeout=60), Events())
    for k in ("sata0", "sata1", "net0", "boot", "scsihw"):
        assert pve.cfg[k] == WIN_CFG[k], k
    assert "scsi0" not in pve.cfg and not any(k.startswith("unused") for k in pve.cfg)
    assert pve.freed == ["NAS2:134/vm-134-disk-2.qcow2"] and pve.state == "running"


def test_missing_drivers_or_silent_agent_stops_before_any_change(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG, drivers=False)
    with pytest.raises(RuntimeError, match="missing driver"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks"}), Events())
    pve = FakePVE(WIN_CFG, agent=False)
    with pytest.raises(RuntimeError, match="Run virtio-win-guest-tools.exe"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks"}), Events())
    assert pve.calls == [] and pve.state == "running"


def test_no_driver_switch_without_proof(tmp_path, monkeypatch):
    """What happened to VM 130: the 'I ran the tools' tick let Ferry switch disks Windows had no driver for.
    Since 0.11.3 nothing changes unless the guest agent answers and shows the drivers."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    cfg = dict(WIN_CFG)
    cfg.pop("agent", None)
    pve = FakePVE(cfg, agent=False)
    with pytest.raises(RuntimeError, match="guest agent doesn't answer"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}, drivers_confirmed=True), Events())
    assert pve.cfg == cfg and pve.state == "running" and pve.calls == []
    pve.state = "stopped"
    with pytest.raises(RuntimeError, match="Start the VM first"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks"}), Events())
    assert pve.cfg == cfg


def test_backup_runs_while_stopped_and_cpu_fixes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    rep = fixer.apply_fixes(pve, 134, opts(fixes={"cpu", "sockets"}, backup_storage="ProxmoxBackupServer"), Events())
    assert rep["backup"].startswith("ProxmoxBackupServer:backup/vm/134/")
    assert (pve.cfg["cpu"], pve.cfg["sockets"], pve.cfg["cores"]) == ("x86-64-v2-AES", 1, 4)
    assert pve.cfg["sata0"] == WIN_CFG["sata0"]                     # disks untouched
    numa = fixer.plan(WIN_CFG, opts(fixes={"numa"}))[0]
    assert numa == {"numa": 1}


def test_preview_lines():
    lines = fixer.preview(WIN_CFG, opts(fixes={"disks", "cpu", "tempdisk"}))
    assert any(ln.startswith("scsi0: (not set)  →  NAS2:134/vm-134-disk-0.qcow2") for ln in lines)
    assert any(ln.startswith("sata0: remove") and "kept as above" in ln for ln in lines)
    assert any(ln.startswith("cpu: kvm64  →  x86-64-v2-AES") for ln in lines)
    assert any("temporary disk NAS2:134/vm-134-disk-2.qcow2" in ln and "(deleted)" in ln for ln in lines)


def test_verify_catches_orphans_and_lost_macs():
    after = dict(WIN_CFG)
    after.pop("sata1")
    after["unused0"] = "NAS2:134/vm-134-disk-1.qcow2"
    after["net0"] = "virtio,bridge=vmbr0"
    p = fixer.verify(WIN_CFG, after)
    assert any("attached 0 times" in x for x in p) and any("unused" in x for x in p) and any("MAC" in x for x in p)
    assert fixer.verify(WIN_CFG, WIN_CFG) == []


def test_netkeep_capture_and_reapply_script():
    out = ('noise\nFERRYNET={"mac":"BC-24-11-AA-BB-CC","alias":"Ethernet","dhcp":"Disabled",'
           '"addresses":{"ip":"10.0.0.5","prefix":24,"family":"IPv4"},"gateways":"10.0.0.1","dns4":["10.0.0.2"],'
           '"dns6":null,"category":"DomainAuthenticated"}')
    saved = netkeep.parse_capture(out)
    assert saved[0]["addresses"] == [{"ip": "10.0.0.5", "prefix": 24, "family": "IPv4"}]
    assert saved[0]["gateways"] == ["10.0.0.1"] and saved[0]["dns6"] == []
    assert netkeep.static_adapters(saved) == saved
    script = netkeep.reapply_script(saved)
    assert "__DATA__" not in script and "ConvertFrom-Json" in script and "10.0.0.5" not in script   # data travels base64
    import base64
    blob = script.split("FromBase64String('")[1].split("'")[0]
    assert json.loads(base64.b64decode(blob))[0]["mac"] == "BC-24-11-AA-BB-CC"
    good, bad = netkeep.parse_reapply("GHOST_REMOVED x\nOK BC-24 10.0.0.5/24\nGHOST_KEPT y\nFAIL m boom")
    assert len(good) == 2 and len(bad) == 2
    assert "10.0.0.5/24, gateway 10.0.0.1, DNS 10.0.0.2" in netkeep.describe(saved)
    cmd = netkeep.ps_command("Write-Output 'x y'")
    assert cmd[-2] == "-EncodedCommand" and base64.b64decode(cmd[-1]).decode("utf-16-le") .endswith("\nWrite-Output 'x y'")
    with pytest.raises(ValueError):
        netkeep.parse_capture("nothing here")


def test_prepare_on_any_vm(monkeypatch):
    from ferry import winopt

    cfg = {"name": "x", "ostype": "win11", "scsihw": "lsi", "ide0": "NAS2:1/vm-1-disk-0.qcow2,size=10G",
           "ide2": "none,media=cdrom", "net0": "e1000=AA:BB:CC:DD:EE:FF,bridge=vmbr0"}
    pve = FakePVE(cfg)
    pve.find_iso_anywhere = lambda p: "NAS2-ISO:iso/virtio-win.iso"
    monkeypatch.setattr(winopt, "check_iso", lambda dst, iso, ev: "x")
    winopt.prepare_virtio(pve, 1, None, None, Events())
    c = pve.cfg
    assert c["ide2"] == "NAS2-ISO:iso/virtio-win.iso,media=cdrom" and c["scsi30"] == "NAS2:1,iothread=1"
    assert c["scsihw"] == "virtio-scsi-single" and c["agent"] == "enabled=1"
    assert "ferry-virtio-temp=scsi30;cd=ide2" in c["description"]
    # boot disk already on the emulated SCSI controller: the controller is left alone and no temp disk is added
    pve = FakePVE({"name": "y", "ostype": "win10", "scsihw": "lsi", "scsi0": "s:1/vm-1-disk-0.raw,size=1G", "agent": "1"})
    pve.find_iso_anywhere = lambda p: "NAS2-ISO:iso/virtio-win.iso"
    winopt.prepare_virtio(pve, 1, None, None, Events())
    assert pve.cfg["scsihw"] == "lsi" and "scsi30" not in pve.cfg and pve.cfg["ide2"].startswith("NAS2-ISO")


# ---- shutdown when the agent is switched on but not installed ---------------------------------------------------
class _Node:
    def __init__(self, agent, answers):
        self.agent_cfg, self.answers, self.calls, self.state = agent, answers, [], "running"

    def __call__(self, *a):
        return self

    def __getattr__(self, name):
        return _Call(self, name)


class _Call:
    def __init__(self, root, path):
        self.root, self.path = root, path

    def __call__(self, *a):
        return self

    def __getattr__(self, name):
        return _Call(self.root, f"{self.path}.{name}")

    def get(self, **kw):
        r = self.root
        if self.path.endswith("config"):
            return {"agent": r.agent_cfg}
        if self.path.endswith("current"):
            return {"status": r.state}
        return {}

    def post(self, **kw):
        r = self.root
        r.calls.append((self.path.split(".")[-1], kw))
        if self.path.endswith("ping") and not r.answers:
            raise RuntimeError("QEMU guest agent is not running")
        if self.path.endswith(("monitor", "shutdown")):
            r.state = "stopped"
        return {}


@pytest.mark.parametrize("agent,answers,expected", [
    ("1", False, "monitor"),            # switched on, not installed: press the power button
    ("enabled=1", True, "shutdown"),    # agent answers: normal Proxmox shutdown
    ("0", False, "shutdown"),           # agent off: Proxmox presses the button itself
])
def test_shutdown_without_agent(agent, answers, expected):
    from ferry.connectors.proxmox import ProxmoxConnector

    c = ProxmoxConnector.__new__(ProxmoxConnector)
    c.api, c.node = _Node(agent, answers), "pve3"
    c.shutdown(134, timeout=1)
    sent = [n for n, _ in c.api.calls if n in ("monitor", "shutdown")]
    assert sent == [expected]
    if expected == "monitor":
        assert c.api.calls[-1][1] == {"command": "system_powerdown"}


def test_capture_ignores_powershell_progress_records():
    # what Windows Server 2022 really sent back: JSON, then CLIXML progress records from stderr
    out = ('FERRYNET=[{"alias":"Ethernet","dhcp":"Disabled","addresses":[{"prefix":21,"ip":"172.16.2.232",'
           '"family":"IPv4"}],"gateways":["172.16.0.17"],"dns4":["172.16.1.1","172.16.1.4"],"category":"",'
           '"mac":"BC-24-11-DB-FC-1A","dns6":[]}]\r\n#< CLIXML\r\n<Objs Version="1.1.0.1"><Obj S="progress"/></Objs>')
    saved = netkeep.parse_capture(out)
    assert saved[0]["mac"] == "BC-24-11-DB-FC-1A"
    assert saved[0]["addresses"] == [{"ip": "172.16.2.232", "prefix": 21, "family": "IPv4"}]
    assert netkeep.static_adapters(saved)


def test_guest_scripts_turn_progress_off():
    import base64

    cmd = netkeep.ps_command("Get-NetAdapter")
    script = base64.b64decode(cmd[-1]).decode("utf-16-le")
    assert script.startswith("$ProgressPreference = 'SilentlyContinue'")


def test_missing_settings_reads_what_windows_will_use():
    saved = [{"mac": "BC-24-11-DB-FC-1A", "alias": "Ethernet", "dhcp": "Disabled",
              "addresses": [{"ip": "172.16.2.232", "prefix": 21, "family": "IPv4"}], "gateways": ["172.16.0.17"],
              "dns4": ["172.16.1.1"], "dns6": [], "category": ""}]
    # what VM 134 really had after the first try: the address stored, but DHCP still on
    half = 'FERRYCHK=[{"mac":"BC-24-11-DB-FC-1A","dhcp":1,"ips":["172.16.2.232"]}]\r\n'
    assert netkeep.missing_settings(saved, half) == ["BC-24-11-DB-FC-1A"]
    good = 'FERRYCHK=[{"mac":"BC-24-11-DB-FC-1A","dhcp":0,"ips":"172.16.2.232"}]'
    assert netkeep.missing_settings(saved, good) == []
    assert netkeep.missing_settings(saved, 'FERRYCHK=[]') == ["BC-24-11-DB-FC-1A"]
    assert "EnableDHCP -Value 0" in netkeep.REAPPLY_PS



# ---- C1: scsi30 is deleted only when it is provably Ferry's own temporary disk -------------------------------------
def _with(cfg, **kw):
    c = dict(cfg)
    c.update(kw)
    return c


def test_user_disk_at_scsi30_is_never_deleted():
    from ferry.winopt import ferry_temp_disk

    big = "ceph:vm-134-disk-9,size=2T"
    no_marker = _with(WIN_CFG, scsi30=big, description="data server")
    with_marker = _with(WIN_CFG, scsi30=big)            # marker present, but a 2 TB disk is not Ferry's 1 GiB disk
    for cfg in (no_marker, with_marker):
        assert ferry_temp_disk(cfg) is None
        for fixes in ({"disks"}, {"nics"}, {"disks", "nics", "tempdisk"}):
            sets, deletes = fixer.plan(cfg, opts(fixes=fixes))
            assert "scsi30" not in deletes and "scsi30" not in sets
        assert not any("temporary disk" in ln for ln in fixer.preview(cfg, opts(fixes={"disks", "tempdisk"})))
    # Ferry's own disk: deleted only with the tick, and the preview names the volume
    assert ferry_temp_disk(WIN_CFG) == "NAS2:134/vm-134-disk-2.qcow2"
    assert "scsi30" not in fixer.plan(WIN_CFG, opts(fixes={"disks", "nics"}))[1]
    assert "scsi30" in fixer.plan(WIN_CFG, opts(fixes={"disks", "tempdisk"}))[1]
    assert any("vm-134-disk-2.qcow2" in ln and "deleted" in ln
               for ln in fixer.preview(WIN_CFG, opts(fixes={"disks", "tempdisk"})))


def test_apply_rechecks_scsi30_before_deleting(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)
    sets, deletes = fixer.plan(WIN_CFG, opts(fixes={"disks", "tempdisk"}))
    pve.cfg["scsi30"] = "ceph:vm-134-disk-9,size=2T"    # swapped in after the preview
    fixer._apply(pve, 134, sets, deletes, Events())
    assert pve.cfg.get("scsi30") == "ceph:vm-134-disk-9,size=2T" and not pve.freed


def test_prepare_does_not_claim_a_user_disk_at_scsi30():
    from ferry import winopt

    class Dst:
        node = "pve3"

        def __init__(self):
            self.cfg = _with(WIN_CFG, scsi30="local-lvm:vm-100-disk-30,size=500G", description="db")
            self.cfg.pop("ide2")

        def config(self, vmid):
            return dict(self.cfg)

        def set_config(self, vmid, **kw):
            self.cfg.update(kw)

    d = Dst()
    monkey_iso = winopt.get_virtio_iso
    winopt.get_virtio_iso = lambda *a, **k: "NAS2-ISO:iso/virtio-win.iso"
    try:
        winopt.prepare_virtio(d, 134, None, None, Events())
    finally:
        winopt.get_virtio_iso = monkey_iso
    assert d.cfg["scsi30"] == "local-lvm:vm-100-disk-30,size=500G"
    assert "ferry-virtio-temp=;" in d.cfg["description"]
    assert winopt.ferry_temp_disk(d.cfg) is None
    assert "scsi30" not in fixer.plan(d.cfg, opts(fixes={"disks", "nics", "tempdisk"}))[1]


def test_plan_switch_never_moves_a_disk_onto_scsi30():
    from ferry.winopt import plan_switch

    cfg = {f"scsi{i}": f"s:vm-1-disk-{i},size=1G" for i in range(29)}
    cfg.update({"scsihw": "lsi", "sata0": "s:vm-1-disk-99,size=8G", "ostype": "win10"})
    changes, delete, _ = plan_switch(cfg, cpus=2)
    assert "scsi29" in changes and "scsi30" not in changes
    cfg["sata1"] = "s:vm-1-disk-98,size=8G"
    with pytest.raises(ValueError, match="No free SCSI slot"):
        plan_switch(cfg, cpus=2)


def test_cancelling_the_iso_download_does_not_fall_back_to_the_node(monkeypatch):
    """Audit M4."""
    from ferry import winopt
    from ferry.events import Cancelled

    class Resp:
        headers = {"content-length": "10"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, n):
            yield b"x" * 5
            yield b"x" * 5

    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp())

    class Dst:
        node = "pve1"
        asked = False

        def find_iso_anywhere(self, prefix):
            return None

        def iso_storages(self):
            return ["local"]

        def download_iso(self, *a):
            Dst.asked = True

    ev = Events()
    ev.is_cancelled = lambda: True
    with pytest.raises(Cancelled):
        winopt.get_virtio_iso(Dst(), ev)
    assert not Dst.asked


def test_ssh_without_a_key_says_how_to_fix_it():
    import paramiko

    from ferry.trust import connect_ssh

    class Client:
        def connect(self, *a, **k):
            raise paramiko.SSHException("No authentication methods available")
    with pytest.raises(RuntimeError, match="Set up SSH key"):
        connect_ssh(Client(), "172.16.0.46", 22, username="root")


def test_failed_backup_starts_the_vm_again_unchanged(tmp_path, monkeypatch):
    """What happened to VM 115: the backup was refused after the clean shutdown, and the VM stayed off (audit M2)."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG)

    def refused(vmid, storage, ev=None):
        raise RuntimeError("400 Bad Request: Parameter verification failed.")
    pve.backup = refused
    with pytest.raises(RuntimeError, match="backup failed.*Nothing was changed and the VM was started again"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}, backup_storage="ProxmoxBackupServer"), Events())
    assert pve.state == "running"
    assert pve.cfg["sata0"] == WIN_CFG["sata0"] and pve.cfg["net0"] == WIN_CFG["net0"]


def test_backup_uses_the_api_spelling_of_notes():
    from ferry.connectors.proxmox import ProxmoxConnector

    sent = []

    class Node:
        def __init__(self, path=""):
            self.path = path

        def __call__(self, *a):
            return self

        def __getattr__(self, n):
            return Node(self.path + "." + n)

        def post(self, **kw):
            sent.append(kw)
            return "UPID:x"

        def get(self, **kw):
            return [{"ctime": 4102444800, "volid": "pbs:backup/vm/115/x"}]

    c = ProxmoxConnector.__new__(ProxmoxConnector)
    c.api, c.node = Node(), "pve3"
    c.wait_task = lambda *a, **k: None
    assert c.backup(115, "pbs") == "pbs:backup/vm/115/x"
    assert "notes-template" in sent[0] and "notes_template" not in sent[0]


def test_ignored_shutdown_waits_for_the_user_instead_of_failing(monkeypatch):
    """What happened to VM 130: Windows ignored the power button twice and the run failed after 5 minutes."""
    clock = [0.0]
    monkeypatch.setattr(fixer.time, "time", lambda: clock[0])
    monkeypatch.setattr(fixer.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    class Dst:
        polls = 0

        def shutdown(self, vmid, timeout=300):
            raise TimeoutError("ignored")

        def status(self, vmid):
            Dst.polls += 1
            return "stopped" if Dst.polls > 3 else "running"     # the user shuts Windows down after a while
    ev = Events()
    fixer.power_off(Dst(), 130, ev)
    assert Dst.polls == 4

    class Never(Dst):
        def status(self, vmid):
            return "running"
    with pytest.raises(RuntimeError, match="still running after waiting 15 minutes, so nothing was changed"):
        fixer.power_off(Never(), 130, ev)



def test_staged_driver_without_a_virtio_disk_is_not_enough(tmp_path, monkeypatch):
    """What happened to VM 130: vioscsi.inf was in the driver store, but Ferry's temporary disk had been removed, so
    Windows never made vioscsi a boot-start service and couldn't boot from the VirtIO disk."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    pve = FakePVE(WIN_CFG, drivers="staged")
    with pytest.raises(RuntimeError, match="hasn't set it up to start at boot"):
        fixer.apply_fixes(pve, 134, opts(fixes={"disks", "nics"}), Events())
    assert pve.cfg == WIN_CFG and pve.state == "running"
    from ferry import winopt

    assert winopt.drivers_installed(pve, 134, boot_disk=False)[0] is True     # a network-only fix is fine
    info = fixer.inspect(pve, 134)
    assert info["drivers"] is False and info["drivers_detail"].startswith("The VirtIO SCSI driver is installed")


def test_ferry_key_saved_by_an_older_snap_revision_is_still_ferrys(monkeypatch, tmp_path):
    """After the Snap update (revision 12 to 13) the saved connection still named .../ferry-v2v/12/...:
    Ferry didn't recognise its own key, sent no passphrase, and SSH failed with 'Private key file is encrypted'."""
    from ferry import paths

    cur = tmp_path / "snap" / "ferry-v2v" / "13" / ".config" / "ferry"
    cur.mkdir(parents=True)
    monkeypatch.setattr(paths, "config_dir", lambda: cur)
    old = "/home/faisal/snap/ferry-v2v/12/.config/ferry/id_ed25519"
    assert paths.is_ferry_key(old)
    assert paths.resolve_key(old) == str(cur / "id_ed25519")
    assert paths.resolve_key("~/.ssh/id_rsa") == "~/.ssh/id_rsa"          # the user's own key: untouched
    assert not paths.is_ferry_key("/home/faisal/.ssh/id_ed25519")
