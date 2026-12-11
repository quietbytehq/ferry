"""Tests for the v0.7.0 fixes (security assessment of v0.6.1)."""

import datetime
import json

import pytest

from ferry.models import Disk, Firmware, Nic, OSFamily, VMSpec

GiB = 1024**3


def vm(name="dc01", fw=Firmware.BIOS, guest="windows2019srv_64Guest", os=OSFamily.WINDOWS, cpus=2, cps=2, disks=(10,), macs=()):
    return VMSpec(name, "vmware", cpus, cps, 2048, fw, os, guest, "off", False,
                  [Disk(f"d{i}", s * GiB, None, "x") for i, s in enumerate(disks)],
                  [Nic(f"n{i}", m, "VM Network") for i, m in enumerate(macs)])


@pytest.fixture
def cfgdir(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    return tmp_path


# ---- S6 / B3: names and MACs
def test_proxmox_names():
    from ferry.naming import proxmox_name

    assert proxmox_name("web_01") == "web-01"
    assert proxmox_name("-old-") == "old"
    assert proxmox_name("a..b") == "a.b"
    assert proxmox_name("ünïcode server") == "n-code-server"
    assert proxmox_name("") == "vm"


def test_hyperv_names_cannot_escape_folder():
    from ferry.naming import hyperv_name

    for bad in ("C:\\Users\\Public", "..\\..\\Windows", "web/app", "db:prod"):
        n = hyperv_name(bad)
        assert "\\" not in n and "/" not in n and ":" not in n and ".." not in n
    assert hyperv_name("con") == "con_"
    assert hyperv_name("DC01 (old)") == "DC01 _old_"


def test_mac_validation():
    from ferry.naming import valid_mac

    assert valid_mac("00:50:56:AA:BB:CC") == "00:50:56:aa:bb:cc"
    assert valid_mac("00-50-56-aa-bb-cc") == "00:50:56:aa:bb:cc"
    assert valid_mac("00:50:56:aa:bb:cc,rate=1") is None
    assert valid_mac("") is None


# ---- B7 / B2
def test_cpu_topology_keeps_all_vcpus():
    from ferry.naming import cpu_topology

    assert cpu_topology(3, 2, keep=True) == (1, 3)
    assert cpu_topology(4, 2, keep=True) == (2, 2)
    assert cpu_topology(4, 8, keep=True) == (1, 4)


def test_ostype_without_profile():
    from ferry.naming import proxmox_ostype

    assert proxmox_ostype(vm(guest="winNetStandard")) == "w2k3"
    assert proxmox_ostype(vm(guest="windows2019srv_64Guest")) == "win10"
    assert proxmox_ostype(vm(guest="rhel4", os=OSFamily.LINUX)) == "l26"
    assert proxmox_ostype(vm(guest="other24xLinux", os=OSFamily.LINUX)) == "l24"
    assert proxmox_ostype(vm(guest="freebsd64Guest", os=OSFamily.OTHER)) == "other"


# ---- B1: legacy adapter on Generation 2 is caught before copying
class FakeHyperV:
    platform = "hyperv"

    def host_info(self):
        return {"Caption": "Windows Server 2022", "Build": 20348, "LPs": 16, "MemTotal": 64 * GiB, "MemFree": 32 * GiB,
                "Switches": ["LAN"], "VMs": ["existing"], "VmPath": "D:\\Hyper-V"}

    def storage(self):
        from ferry.connectors.base import StoragePool

        return [StoragePool("D:", 4096 * GiB, 2048 * GiB, "ntfs")]

    def vm_root(self, vol, name):
        return f"D:\\Hyper-V\\{name}"

    def dir_has_files(self, d):
        return False


def _hv_plan(spec, opt):
    from ferry.migrate import _plan_hyperv
    from ferry.preflight import PreflightResult

    pf = PreflightResult()
    _plan_hyperv(None, FakeHyperV(), spec, opt, pf)
    return pf


def test_b1_legacy_on_gen2_fails_preflight():
    from ferry.migrate import Options

    pf = _hv_plan(vm(fw=Firmware.UEFI), Options(storage="D:", bridge="LAN", legacy_nic=True))
    assert not pf.passed
    assert any(c.name == "Network adapter" and c.status == "fail" for c in pf.checks)
    assert _hv_plan(vm(fw=Firmware.UEFI), Options(storage="D:", bridge="LAN")).passed


def test_hyperv_plan_uses_safe_name():
    from ferry.migrate import Options

    pf = _hv_plan(vm(name="..\\..\\Windows"), Options(storage="D:", bridge="LAN"))
    assert pf.passed
    assert any(c.name == "VM name" and "_" in c.detail for c in pf.checks)


def test_hyperv_resume_skips_done_disks_in_space_check():
    from ferry.migrate import Options

    big = vm(disks=(900, 900))  # needs (1800 + 900 temp) x 1.1 = 2970 GiB > 2048 free...
    assert not _hv_plan(big, Options(storage="D:", bridge="LAN")).passed
    opt = Options(storage="D:", bridge="LAN", resume={"vmid": "D:\\Hyper-V\\dc01", "done": {"0": {"volume": "x"}}})
    assert _hv_plan(big, opt).passed  # ...one done: (900 + 900 temp) x 1.1 = 1980 GiB fits


# ---- B12: options survive the report, finished disks are reused
def test_options_roundtrip_with_windows_profile():
    from ferry.migrate import Options, options_from_dict, options_to_dict
    from ferry.winopt import WinProfile

    o = Options(storage="local-lvm", node="pve2", win=WinProfile(cpu_type="host"), resume={"vmid": 5})
    d = json.loads(json.dumps(options_to_dict(o)))
    back = options_from_dict(d)
    assert back.node == "pve2" and back.win.cpu_type == "host" and back.resume is None


def test_resumed_disk_is_verified():
    from ferry.migrate import _resumed_disk

    d = _resumed_disk(1, Disk("Hard disk 2", 10 * GiB, None, "x"), {"1": {"volume": "local-lvm:vm-1-disk-1", "sha256": "ab"}})
    assert d.verified and d.volume == "local-lvm:vm-1-disk-1" and d.index == 1


# ---- S1: certificates
def _self_signed():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "pve1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1)).sign(k, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.DER)


def test_tls_trust_on_first_use(cfgdir, monkeypatch):
    from ferry import trust

    der = [_self_signed()]
    monkeypatch.setattr(trust, "fetch_cert", lambda host, port, legacy=False, timeout=10: der[0])
    with pytest.raises(trust.TrustError) as e:
        trust.check_tls("10.0.0.30", 8006)
    assert not e.value.changed and e.value.data["spki"].startswith("sha256//")
    trust.accept(e.value)
    assert trust.check_tls("10.0.0.30", 8006)["fingerprint"] == e.value.fingerprint
    der[0] = _self_signed()  # the server now presents a different certificate
    with pytest.raises(trust.TrustError) as e2:
        trust.check_tls("10.0.0.30", 8006)
    assert e2.value.changed and e2.value.old == e.value.fingerprint


# ---- S2: SSH host keys
def test_ssh_unknown_key_raises_and_accept_writes_known_hosts(cfgdir):
    import paramiko

    from ferry import trust
    from ferry.paths import known_hosts

    key = paramiko.RSAKey.generate(1024)
    with pytest.raises(trust.TrustError) as e:
        trust.AskPolicy(22).missing_host_key(None, "10.0.0.31", key)
    trust.accept(e.value)
    line = known_hosts().read_text().strip()
    assert line.startswith("10.0.0.31 ssh-rsa ")
    c = trust.paramiko_client(22)
    assert c.get_host_keys().lookup("10.0.0.31") is not None
    with pytest.raises(trust.TrustError):
        trust.AskPolicy(2222).missing_host_key(None, "10.0.0.31", key)


# ---- S4: Ferry's key is encrypted, older plain keys are upgraded in place
def test_ferry_key_encrypted_and_upgraded(cfgdir, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ferry import config, sshkeys
    from ferry.paths import ferry_key

    secrets = {}
    monkeypatch.setattr(config, "get_secret", lambda n: secrets.get(n))
    monkeypatch.setattr(config, "set_secret", lambda n, v: secrets.__setitem__(n, v))
    # an old v0.6 plain key
    k = Ed25519PrivateKey.generate()
    ferry_key().parent.mkdir(parents=True, exist_ok=True)
    ferry_key().write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                            serialization.NoEncryption()))
    publine = k.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    ferry_key().with_suffix(".pub").write_text(publine + " ferry\n")
    path, pub = sshkeys.ensure_key()
    raw = ferry_key().read_bytes()
    with pytest.raises((TypeError, ValueError)):
        serialization.load_ssh_private_key(raw, password=None)
    again = serialization.load_ssh_private_key(raw, password=secrets[sshkeys.PASSPHRASE_NAME].encode())
    assert again.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode() == publine
    import paramiko

    paramiko.Ed25519Key.from_private_key_file(path, password=secrets[sshkeys.PASSPHRASE_NAME])


# ---- B6: callbacks into closed windows are dropped
def test_safe_callback_drops_deleted_widget_errors():
    from ferry.gui.workers import safe

    def gone(*_):
        raise RuntimeError("Internal C++ object (QLabel) already deleted.")

    safe(gone)("x")  # no exception
    with pytest.raises(RuntimeError):
        safe(lambda *_: (_ for _ in ()).throw(RuntimeError("real problem")))("x")


# ---- B5: snap keyring hint
def test_keyring_hint_in_snap(monkeypatch):
    from ferry.config import _keyring_hint

    monkeypatch.setenv("SNAP", "/snap/ferry-v2v/x1")
    assert "snap connect ferry-v2v:password-manager-service" in _keyring_hint()


def test_old_windows_gets_ide_and_e1000():
    from ferry.migrate import Options
    from ferry.models import Disk, Firmware, OSFamily, VMSpec

    def spec(gid, n=1):
        disks = [Disk(label=f"d{i}", capacity_bytes=1 << 30, used_bytes=None, source_path=f"[ds] v/v{i}.vmdk") for i in range(n)]
        return VMSpec("v", "vmware", 1, 1, 1024, Firmware.BIOS, OSFamily.WINDOWS, gid, "poweredOff", False, disks)

    o = Options(storage="s", bridge="vmbr0")
    assert (o.bus_for(spec("winNetStandardGuest")), o.nic_for(spec("winNetStandardGuest"))) == ("ide", "e1000")
    assert o.bus_for(spec("winXPProGuest", 5)) == "sata"
    assert (o.bus_for(spec("windows2019srv_64Guest")), o.nic_for(spec("windows2019srv_64Guest"))) == ("sata", "e1000e")
    o.disk_bus, o.nic_model = "scsi", "virtio"
    assert (o.bus_for(spec("winNetStandardGuest")), o.nic_for(spec("winNetStandardGuest"))) == ("scsi", "virtio")


def test_hash_of_rejects_empty_output():
    import pytest

    from ferry.migrate import _hash_of
    from ferry.sshrun import Result

    good = "e" * 64
    assert _hash_of(Result(0, f"{good}  /x\n", ""), "d") == good
    with pytest.raises(RuntimeError, match="no checksum"):
        _hash_of(Result(0, "", ""), "d")
    with pytest.raises(RuntimeError, match="no checksum"):
        _hash_of(Result(1, "", "sha256sum: /x: No such file"), "d")


def test_parse_import_output_all_proxmox_versions():
    from ferry.connectors.proxmox import parse_import_output

    pve9 = "transferred 40.0 GiB of 40.0 GiB (100.00%)\nunused0: successfully imported disk 'NAS2:128/vm-128-disk-0.qcow2'\n"
    pve8 = "transferred 1.0 GiB of 1.0 GiB (100.00%)\nSuccessfully imported disk as 'unused0:local-lvm:vm-101-disk-0'\n"
    assert parse_import_output(pve9) == "NAS2:128/vm-128-disk-0.qcow2"
    assert parse_import_output(pve8) == "local-lvm:vm-101-disk-0"
    assert parse_import_output("transferred 1.0 GiB\n") is None
