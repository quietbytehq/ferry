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
    assert status(by[101], "CPU type") == BAD and by[101].fixes == ["cpu", "sockets", "numa"]   # Linux: safe fixes only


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
