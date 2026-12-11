from ferry.config import load
from ferry.connectors.vmware import flat_name, os_family, split_ds_path
from ferry.migrate import Options, _curl_config
from ferry.models import Disk, Firmware, OSFamily, VMSpec
from ferry.preflight import FAIL, OK, WARN, SpaceInputs, source_checks, space_checks, space_need

GiB = 1024**3


def vm(*sizes, used=None, state="off", snaps=False, os=OSFamily.LINUX):
    disks = [Disk(f"d{i}", s * GiB, (used[i] * GiB if used else None), f"[ds] v/v{i}.vmdk") for i, s in enumerate(sizes)]
    return VMSpec("v", "vmware", 2, 1, 2048, Firmware.BIOS, os, "x", state, snaps, disks)


def test_ds_path_helpers():
    assert split_ds_path("[datastore 1] web01/web01.vmdk") == ("datastore 1", "web01/web01.vmdk")
    assert flat_name("web01/web01_1.vmdk") == "web01/web01_1-flat.vmdk"


def test_os_family():
    assert os_family("windows2019srv_64Guest") == OSFamily.WINDOWS
    assert os_family("ubuntu64Guest") == OSFamily.LINUX
    assert os_family("freebsd12_64Guest") == OSFamily.OTHER


def test_staging_needs_only_largest_disk():
    n = space_need(vm(100, 40), SpaceInputs(10**15, 10**15, False, margin=0.0))
    assert n.target == 140 * GiB
    assert n.staging == 100 * GiB
    assert n.combined is None


def test_keep_staging_and_same_fs():
    n = space_need(vm(100, 40), SpaceInputs(0, 0, True, keep_staging=True, margin=0.1))
    assert n.staging == int(140 * GiB * 1.1)
    assert n.combined == n.target + n.staging


def test_used_size_option():
    n = space_need(vm(100, used=[30]), SpaceInputs(0, 0, False, margin=0.0, use_used_size=True))
    assert n.target == 30 * GiB


def test_space_fail_and_pass():
    spec = vm(100)
    fails = space_checks(spec, SpaceInputs(50 * GiB, 500 * GiB, False))
    assert fails[0].status == FAIL and fails[1].status == OK
    ok = space_checks(spec, SpaceInputs(200 * GiB, 200 * GiB, False))
    assert all(c.status == OK for c in ok)


def test_source_checks():
    assert any(c.status == FAIL for c in source_checks(vm(10, state="on"), allow_shutdown=False))
    assert any(c.status == WARN for c in source_checks(vm(10, state="on"), allow_shutdown=True))
    assert any(c.status == FAIL for c in source_checks(vm(10, snaps=True), allow_shutdown=False))
    assert all(c.status == OK for c in source_checks(vm(10), allow_shutdown=False))


def test_os_defaults():
    o = Options(storage="local-lvm")
    assert o.bus_for(vm(1, os=OSFamily.WINDOWS)) == "sata"
    assert o.nic_for(vm(1, os=OSFamily.WINDOWS)) == "e1000e"
    assert o.bus_for(vm(1)) == "scsi" and o.nic_for(vm(1)) == "virtio"


def test_curl_config_escapes():
    assert _curl_config("root", 'p"a\\ss') == 'user = "root:p\\"a\\\\ss"\n'


def test_config_save_roundtrip(tmp_path):
    from ferry.config import Endpoint, save

    f = tmp_path / "e.toml"
    eps = {"pve 1": Endpoint("pve 1", "proxmox", "10.0.0.3", "root@pam", node="pve1", ssh_user="root", staging_dir='/x "y"')}
    save(eps, f)
    back = load(f)
    assert back["pve 1"].node == "pve1" and back["pve 1"].staging_dir == '/x "y"'


def test_missing_config_is_empty(tmp_path):
    assert load(tmp_path / "none.toml") == {}


def test_config_load(tmp_path):
    f = tmp_path / "e.toml"
    f.write_text('[endpoints.a]\ntype="vmware"\nhost="h"\nuser="u"\npassword_env="X"\nlegacy_tls=true\n')
    eps = load(f)
    assert eps["a"].legacy_tls is True


def test_relay_hashes_and_copies():
    import hashlib, io
    from ferry.events import Events
    from ferry.transfer import relay

    data = bytes(range(256)) * 50000  # 12.8 MB, crosses chunk boundaries
    out = bytearray()
    extra = hashlib.sha256()
    digest = relay(io.BytesIO(data), out.extend, len(data), "d", Events(), also=(extra,))
    assert bytes(out) == data
    assert digest == hashlib.sha256(data).hexdigest() == extra.hexdigest()


def test_relay_detects_short_source():
    import io, pytest
    from ferry.events import Events
    from ferry.transfer import relay

    with pytest.raises(RuntimeError):
        relay(io.BytesIO(b"x" * 100), lambda b: None, 200, "d", Events())


def test_vhd_footer_checksum():
    from ferry.vhd import chs, footer, verify_footer

    f = footer(40 * GiB)
    assert len(f) == 512 and verify_footer(f)
    assert chs(40 * GiB) == (20560, 16, 255)


def test_hyperv_layout_old_guest():
    from ferry.migrate import hv_layout

    spec = vm(40, 10, 5, 5)
    spec.guest_id = "winNetStandard"
    gen, legacy, slots = hv_layout(spec, Options(storage="D:"))
    assert gen == 1 and legacy is True
    assert slots[:3] == [("IDE", 0, 0), ("IDE", 0, 1), ("IDE", 1, 1)] and slots[3] == ("SCSI", 0, 0)
    spec.firmware = Firmware.UEFI
    spec.guest_id = "windows9Server64Guest"
    gen, legacy, slots = hv_layout(spec, Options(storage="D:"))
    assert gen == 2 and legacy is False and all(s[0] == "SCSI" for s in slots)


def test_cpu_mem_checks():
    from ferry.migrate import cpu_mem_checks

    spec = vm(10)  # 2 vCPU, 2 GiB
    c = cpu_mem_checks(spec, 1, 8 * GiB, 4 * GiB, "x")
    assert c[0].status == FAIL and c[1].status == OK
    c = cpu_mem_checks(spec, 8, 8 * GiB, 1 * GiB, "x")
    assert c[1].status == WARN
    c = cpu_mem_checks(spec, 8, 1 * GiB, 1 * GiB, "x")
    assert c[1].status == FAIL


def test_esx3_inventory_parse():
    from ferry.connectors.esxssh import parse_inventory

    text = """@@VM /vmfs/volumes/storage1/dc01/dc01.vmx
@@STATE off
@@VMX
displayName = "dc01"
guestOS = "winnetstandard"
memsize = "2048"
numvcpus = "2"
scsi0:0.present = "true"
scsi0:0.fileName = "dc01.vmdk"
ide0:0.present = "TRUE"
ide0:0.deviceType = "atapi-cdrom"
ethernet0.present = "true"
ethernet0.networkName = "VM Network"
ethernet0.generatedAddress = "00:50:56:a1:22:33"
@@FILES
502 dc01.vmdk
42949672960 dc01-flat.vmdk
@@DESC dc01.vmdk
createType="vmfs"
RW 83886080 VMFS "dc01-flat.vmdk"
@@END
"""
    (v,) = parse_inventory(text)
    assert v.name == "dc01" and v.cpus == 2 and v.memory_mb == 2048 and v.power_state == "off"
    assert v.disks[0].capacity_bytes == 40 * GiB
    assert v.disks[0].extra["extents"] == ["/vmfs/volumes/storage1/dc01/dc01-flat.vmdk"]
    assert v.nics[0].mac == "00:50:56:a1:22:33" and not v.warnings


def test_windows_ostype_and_virtio_support():
    from ferry.winopt import virtio_supported, windows_ostype

    assert windows_ostype("winNetStandard") == "w2k3"
    assert windows_ostype("windows2019srv_64Guest") == "win10"
    assert windows_ostype("windows2019srvNext_64Guest") == "win11"
    assert windows_ostype("windows7Server64Guest") == "win7"
    assert windows_ostype("winLonghorn64Guest") == "w2k8"
    assert virtio_supported("windows9Server64Guest") and not virtio_supported("winNetEnterprise")


def test_plan_switch_moves_sata_to_virtio_scsi():
    from ferry.winopt import plan_switch

    cfg = {
        "sata0": "freenas-nfs:104/vm-104-disk-1.qcow2,discard=on,ssd=1,size=80G",
        "sata1": "freenas-nfs:104/vm-104-disk-2.qcow2,discard=on,ssd=1,size=200G",
        "ide2": "freenas-nfs:iso/virtio-win.iso,media=cdrom",
        "scsi30": "freenas-nfs:104/vm-104-disk-3.qcow2,iothread=1,size=1G",
        "net0": "e1000e=00:50:56:A1:22:33,bridge=vmbr0",
        "boot": "order=sata0",
        "description": "Migrated by Ferry\nferry-virtio-temp=scsi30;cd=ide2",
    }
    changes, delete, boot = plan_switch(cfg, cpus=4)
    assert changes["scsi0"] == "freenas-nfs:104/vm-104-disk-1.qcow2,size=80G,discard=on,ssd=1,iothread=1"
    assert changes["scsi1"].startswith("freenas-nfs:104/vm-104-disk-2.qcow2")
    assert changes["net0"] == "virtio=00:50:56:A1:22:33,bridge=vmbr0,queues=4"
    assert changes["ide2"] == "none,media=cdrom"
    assert set(delete) == {"sata0", "sata1"}          # scsi30 is removed by the fixer, only when it is Ferry's
    assert boot == "order=scsi0" and changes["scsihw"] == "virtio-scsi-single"


def test_windows_vm_params():
    from ferry.winopt import WinProfile, disk_opts, vm_params

    spec = vm(40, os=OSFamily.WINDOWS)
    spec.guest_id, spec.firmware = "windows2019srv_64Guest", Firmware.UEFI
    p = vm_params(spec, WinProfile(add_tpm=True, cpu_type="host"), "local-lvm")
    assert p["ostype"] == "win10" and p["balloon"] == 0 and p["cpu"] == "host" and p["onboot"] == 1
    assert p["tpmstate0"] == "local-lvm:1,version=v2.0"
    assert disk_opts("sata") == ",cache=none,discard=on,ssd=1" and disk_opts("scsi").endswith(",iothread=1")


def test_host_health_checks():
    from ferry.hosthealth import checks

    res = {c.name.split(": ")[1]: c.status for c in checks(
        {"kvm": "yes", "gov": "powersave", "swappiness": "60", "zfs": "yes", "memtotal": str(64 * GiB),
         "arcmax": "0", "arcsize": str(GiB), "updates": "3", "pve": "pve-manager/9.1"}, "pve1")}
    assert res == {"virtualization": OK, "CPU governor": WARN, "swappiness": WARN, "ZFS ARC": WARN, "updates": WARN}
    res = {c.name.split(": ")[1]: c.status for c in checks({"kvm": "no", "gov": "performance", "swappiness": "10",
                                                            "zfs": "no", "updates": "0"}, "pve1")}
    assert res == {"virtualization": FAIL, "CPU governor": OK, "swappiness": OK, "updates": OK}
