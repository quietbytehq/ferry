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
