<p align="center"><img src="assets/ferry-256.png" width="128" alt="Ferry icon"></p>

# Ferry

**Carry virtual machines between VMware ESXi, Proxmox VE and Hyper-V. Ferry checks space before it starts and verifies the copy after it finishes.**

Ferry runs on any Linux machine and only orchestrates. The disk data flows directly from the source hypervisor to the destination host, so the machine running Ferry needs almost no free space of its own.

| Route | Status |
|---|---|
| VMware ESXi / vCenter 5.x+ (API) → Proxmox VE | ✅ the Proxmox node pulls disks directly |
| VMware ESX 3.x / 4.x over SSH (VirtualCenter 2.x era) → Proxmox VE | ✅ v0.3 |
| VMware (either kind) → Hyper-V | ✅ v0.3: streamed over SMB, converted to VHDX by Windows |
| Proxmox ↔ Hyper-V, Hyper-V → VMware | 🗺 planned |

Migrations are **cold**: the source VM is powered off while its disks are copied.

## The app

Ferry is a desktop app for Linux and Windows. It has four pages:

- **Connections:** add your ESXi/vCenter hosts, Proxmox nodes and Hyper-V hosts, then test them. Passwords are stored in your system keyring (GNOME Keyring or KWallet), never in a file.
- **Migrate:** a four-step flow.
  1. **Choose VM:** pick the source and see every VM with its size, real usage, firmware and any problems.
  2. **Destination:** pick the Proxmox node, storage (with live free space), network bridge, name and options.
  3. **Checks:** Ferry runs every pre-flight check without changing anything. You can't start until they all pass.
  4. **Migrate:** a live progress bar with speed and time left, an activity log, and a Cancel button that cleans up after itself.
- **History:** every migration with its checks and per-disk verification results.
- **Optimize:** a read-only check of every VM already on your Proxmox cluster, whoever created it. Per VM it shows what slows it down (IDE or SATA disks, emulated network cards, CPU type `kvm64` or `host`, sockets without NUMA, more vCPUs than the host has threads, guest agent off, virtual IOMMU, host cache) and what to change, plus the vCPU load of every node. **Export to Excel** saves it as a three-sheet report (VMs, every finding, host load). **Fix this VM…** opens a dialog with the recommended changes as checkboxes, shows every setting Ferry will send to Proxmox, and only runs after you confirm (see below).

Several VMs can be migrated as a **batch** (select them with Ctrl or Shift), started now or at a set time. **Export list** on the Choose VM step saves an inventory with readiness and estimated copy time.

## What a migration does

1. **Pre-flight checks**, with no changes made:
   - The source VM is off (or "shut down the source" is ticked) and has no snapshots, no encrypted disks and no unsupported disk types.
   - Destination storage has room for the full disk size plus a safety margin (10% by default).
   - Staging space on the Proxmox node fits the largest disk. Disks are processed one at a time, and if staging and storage share a filesystem, the two needs are added together.
   - The node has enough free RAM, the VM name is free, and `curl`, `qemu-img` and `dd` are present.
   - Hardware mapping: BIOS/UEFI, disk bus and network card, with a warning if a Windows guest would need VirtIO drivers.
2. **Transfer:** the Proxmox node pulls each flat VMDK directly from ESXi over HTTPS into a sparse raw file. The machine running Ferry needs no space for disk data.
3. **Import:** `qm disk import` into the storage you chose, then the disk is attached and the boot order set.
4. **Verify each disk:**
   - byte size equals the source disk size
   - `qemu-img compare` runs block by block between the staged copy and the imported volume
   - optional end-to-end checksum: sha256/md5 of the flat file on the ESXi host compared with the copy on Proxmox
   - optional boot test: starts the VM and waits for the QEMU guest agent
5. **Report:** saved to `~/.local/share/ferry/reports/` and shown on the History page. If anything fails or you cancel, the half-built VM is removed automatically.

The source VM is never modified, apart from an optional guest shutdown.

## Install

Download from the [latest release](https://github.com/quietbytehq/ferry/releases/latest):

| System | File |
|---|---|
| Windows 10/11, Server 2019+ | `Ferry-<version>-Setup.exe` (installer) or `…-windows-x64-portable.zip` |
| Ubuntu / Debian | `ferry_<version>_amd64.deb` → `sudo apt install ./ferry_<version>_amd64.deb` |
| Any Linux | `Ferry-<version>-x86_64.AppImage` → `chmod +x` and run |
| Snap | `sudo snap install ferry-v2v --edge`, then `sudo snap connect ferry-v2v:password-manager-service` |

Windows uses its built-in OpenSSH client (Settings → Optional features → OpenSSH Client, present by default on Windows 10 1809+ and Server 2019+).

From source:

```bash
git clone https://github.com/quietbytehq/ferry.git && cd ferry
python3 -m venv .venv && .venv/bin/pip install -e .
./scripts/install-launcher.sh      # Linux: adds Ferry to your applications menu
```

### Releasing

Bump the version in `pyproject.toml`, `src/ferry/__init__.py` and `snap/snapcraft.yaml`, then push a tag `vX.Y.Z`. GitHub Actions builds the Windows installer and zip, the AppImage, .deb and snap, attaches them to a GitHub release, and publishes the snap to the `edge` channel.

### What each host needs

- **ESX 3.x / 4.x (SSH):** SSH with root login allowed (`/etc/ssh/sshd_config`: `PermitRootLogin yes`, then `service sshd restart`). Add every ESX host that holds VMs as its own connection; VirtualCenter itself is not needed. Ferry uses your system's OpenSSH with the old algorithms these hosts need, for that connection only.
- **ESXi / vCenter 5.x+ (API):** an account that can read the inventory and download datastore files.
- **Proxmox VE (single node or cluster):** API access (`root@pam`) plus key-based SSH as root. In the connection form click **Set up SSH key**: Ferry creates its own key and installs it with the root password (on a cluster, once covers every node). Ferry checks the chosen node is online, the cluster has quorum, the node has enough CPU and RAM, and the storage (local, NFS/NAS ...) is active on that node. On NFS and other file storages, disks are stored as qcow2 so snapshots work.
- **Hyper-V:** PowerShell remoting (`Enable-PSRemoting -Force`), file sharing with the admin shares (`C$`, `D$`), and a local administrator account. Ferry checks logical CPUs, free and total RAM, the virtual switch, free space on the chosen volume (disks plus one temporary full-size copy), and that the VM name and folder are free. BIOS VMs become Generation 1 and UEFI VMs Generation 2. Old guests (Windows 2000/2003/XP, RHEL ≤ 5 …) get a legacy network adapter and IDE disks so they boot without integration services.

### Proxmox host health check

Part of the pre-flight checks, read-only. Ferry never changes your hosts. For the target node it reports VT-x/AMD-V (KVM), CPU governor, swappiness, ZFS ARC cap and pending updates, each with the exact command to fix it.

### Security

- **Trust on first use.** The first time Ferry meets a server it shows the certificate (or SSH host key) fingerprint and asks you to confirm it. Ferry remembers what you approve and refuses, with a warning, if it ever changes.
  - **SSH** (Proxmox nodes, ESX hosts): the host key is checked on the connection itself, before any password or key is offered.
  - **The Proxmox node's disk download** is pinned to the certificate you approved, or, for a connection set to trust CA-signed certificates, checked against the node's CA list. It never runs without a check.
  - **HTTPS logins to vCenter/ESXi, Proxmox and WinRM** are pinned to the certificate you approved: the connection that carries your password is the one that is checked, and a different certificate ends the connection before anything is sent. Proxmox accounts with two-factor sign-in need an API token.
- **Passwords** stay in the system keyring, never in files, reports or logs.
- **Proxmox API tokens** are supported (recommended): create a token for a dedicated user in Datacenter → Permissions → API Tokens. The root password is then only typed once, to install Ferry's SSH key, and isn't saved.
- **Ferry's SSH key** is encrypted with a random passphrase kept in the keyring, so the key file alone is useless. **Remove Ferry key** takes it off the host (on a cluster: every node).
- **Hyper-V disk data is sent over encrypted SMB 3** (Windows Server 2012+). Only tick "Allow unencrypted SMB" for older hosts on a trusted network.
- **Untrusted source data:** VM names become safe Proxmox/Windows names, and MAC addresses are accepted only in plain MAC format.
- **Staged disk copies** on the Proxmox node are readable by root only and cleaned up after each disk.
- **ESX 3.x trade-off:** these hosts only speak old SSH algorithms (SHA-1, CBC), so Ferry enables them for those connections only, and the password reaches the SSH helper through an environment variable. Prefer an SSH key on those hosts where possible.
- **Old TLS and SSH, said plainly:** the "Old ESXi (5.x / 6.0): allow old TLS versions" option allows TLS 1.0 and old ciphers for that connection only. The pinned certificate still decides who Ferry talks to, but traffic recorded on the network could be decrypted later by someone who obtains the server's key. Use it only for hosts that need it.
- **Secrets handed to helper programs:** when the `ssh` program needs an ESX password, or the passphrase of Ferry's own key for a disk copy, Ferry passes it to its helper through that one child process's environment. It is never on a command line, but other programs running as you on this computer could read it while the copy runs.
- **Web proxies:** Ferry talks to hypervisors directly and ignores the system proxy for its whole process. On a network that only allows downloads through a proxy, the one internet download (the virtio-win ISO) is done by the Proxmox node instead.
- **A guest's administrator password** (the hands-free driver step) is used for that step only, kept in memory, never saved or logged, and sent only over HTTPS pinned as above or over NTLM-encrypted WinRM.
- **Releases** are built from actions pinned to exact commits, downloaded tools are checksum-verified, and every release has a `SHA256SUMS` file. Windows binaries aren't code-signed yet, so Windows SmartScreen will warn on first run.

### New in 1.0 alpha

- **Proxmox as a source (alpha 3):** a Proxmox VM can be migrated to Hyper-V. Its disks are read on the VM's node through a read-only NBD export (`qemu-nbd`, any of qcow2, raw, VMDK, LVM, LVM-thin, ZFS), streamed through this computer and verified with SHA-256 like every other migration. The VM on Proxmox is not changed or deleted; it is shut down for the copy and stays there as the way back. Not yet: Ceph and iSCSI storages, containers, VMware as a destination. Windows starts its new network card on DHCP, so Ferry reads the static IP settings before the shutdown and lists them in the result.
- **Home page** with where things stand and where to start.
- **Fix several VMs:** on the Optimize page, tick VMs and Ferry makes the default changes one VM after another: backup first, each VM checked before the next begins, one report at the end. Nothing is ticked for you, and one confirmation names every VM and its node.
- **Dry run** in *Fix this VM*: every check of a real run, and what would change, without changing anything.
- **Run reports:** every fix leaves a page (HTML) beside its log: what changed, the restore point, the network settings, the configuration from before.
- **Linux guests in Fix this VM:** disks on IDE/SATA and emulated network cards can move to VirtIO once Ferry has seen, through the guest agent and read-only, that the start-up image holds the VirtIO SCSI driver. Without that proof nothing is switched.
- **More fixes:** `cache=unsafe` back to the safe default, discard on disks that lack it.
- **Hands-free driver step** for Windows with the guest's administrator sign-in.

### Resume

If a disk fails after others finished, Ferry keeps the finished disks (option on by default). Fix the cause, then click **Resume…** on the History page to continue from the failed disk with the same options. Cancel always removes the half-built VM.

### How copies are verified

| Route | Checks |
|---|---|
| ESX 3.x → Proxmox | SHA-256 computed while streaming = SHA-256 of the copy on the node; imported disk = copy (`qemu-img compare`) |
| ESXi API → Proxmox | size; imported disk = copy (`qemu-img compare`); optional hash on the ESXi host |
| any → Hyper-V | SHA-256 while streaming = SHA-256 of the file on the host; VHDX content (read-only mount) = source |

### Windows guests on Proxmox

A migrated Windows VM has no VirtIO drivers yet, so switching it straight to VirtIO disks would stop it booting (INACCESSIBLE_BOOT_DEVICE). Ferry does it in two safe steps.

**1. At migration: the Windows performance profile** (on by default, can be turned off)
- correct Proxmox OS type from the VMware guest ID (win11, win10, win8, win7, w2k8, w2k3, wxp, w2k), which turns on Hyper-V enlightenments and a local-time clock
- QEMU guest agent on, fixed memory (ballooning off), standard VGA
- discard + SSD emulation on every disk so Windows uses TRIM
- CPU type: `x86-64-v2-AES` (live-migratable across the cluster), `x86-64-v3` (needs AVX2 on every node), or `host` (fastest, same-CPU migration only)
- no host cache (`cache=none`, said explicitly) and no virtual IOMMU
- start at boot, and optionally a TPM 2.0 for UEFI VMs
- disks stay on SATA and the network on e1000e, so Windows boots without new drivers
- for Windows 10/11 and Server 2016+: the virtio-win ISO (downloaded once to the node's ISO storage if missing) and a 1 GiB temporary VirtIO SCSI disk are attached

**Fixing VMs that are already on Proxmox** (Optimize page, any VM, whoever created it)
1. If the VM needs VirtIO drivers, **Attach the drivers…** puts the virtio-win CD and a 1 GiB temporary disk in the VM and turns the guest agent on. The ISO is taken from any ISO storage that has one; otherwise Ferry downloads it on your computer and uploads it, so the node needs no internet; the node downloading it is the last resort. The ISO's SHA-256 is recorded on first use and Ferry refuses it if it ever changes (virtio-win publishes no checksum for the ISO).
2. Inside Windows, run `virtio-win-guest-tools.exe` from the CD; it installs the drivers and the QEMU guest agent. Keep the Fix dialog open: it checks the VM every 15 seconds and enables **Apply…** once the agent answers and the drivers are there.
3. **Apply…**: Ferry checks the drivers through the agent (it never switches disks or network without seeing them: Windows can't boot from a disk it has no driver for), saves each network card's static IP settings, applies the Windows settings you ticked, shuts down cleanly (if Windows ignores the request, Ferry asks you to shut it down from inside and carries on when it is off), optionally backs up (vzdump, stop mode, to PBS or another backup storage), then changes the configuration in two steps: the new VirtIO SCSI disk entries are attached first and the old IDE/SATA entries removed second, so a disk is never left orphaned. It checks that every disk is attached exactly once and every MAC address kept, boots, and puts the static IP settings back on the new adapter found by its MAC (removing the old hidden adapter first where Windows allows). If Windows doesn't come back, the exact previous configuration is restored. Only Ferry's own temporary disk is ever deleted: Ferry uses slot `scsi30` for it, and deletes what is there only when its note in the VM description says Ferry created it and the disk is the 1 GiB one Ferry makes. A disk of yours at `scsi30` is left alone, and the preview names the exact volume before anything is deleted. Each run is logged as JSON in Ferry's data folder (`optimize/`).

CPU type and socket changes are offered unticked: they can trigger Windows re-activation and affect per-socket licences. `x86-64-v3` is only offered when every node has AVX2.

**2. After migration: Switch to VirtIO** (History page, uses the same engine)
1. Boot the VM and run `virtio-win-guest-tools.exe` from the CD drive inside Windows.
2. Click **Switch to VirtIO…**. Ferry confirms through the guest agent that `vioscsi` and `netkvm` are installed, shuts Windows down, moves the disks to VirtIO SCSI single (IO thread, discard, SSD) and the network to VirtIO with multiqueue (keeping the MAC), removes the temporary disk, ejects the ISO, and boots.
3. If Windows doesn't come back within 5 minutes, the previous SATA/e1000e configuration is restored and the VM restarted.

At the same step Ferry can also, through the guest agent: set the **High performance** power plan, turn off **hibernation and fast startup**, and **uninstall VMware Tools** (newer VMware Tools sometimes refuse to uninstall outside VMware; Ferry then says so and you remove it by hand).

Older Windows (2012 R2 and earlier, 2008, 2003, XP) gets the profile but stays on IDE or SATA with e1000, since current virtio-win drivers don't support it. Remove VMware Tools once the VM runs on Proxmox.

**Disk format.** On NFS, Ferry uses qcow2 so VM snapshots work. On ZFS-backed storage qcow2 is copy-on-write on top of copy-on-write, which slows small random writes; choose **raw (faster, no VM snapshots)** on the Destination step for busy servers. Ferry remembers your choice.

**CPU sockets.** Every new VM gets one socket with all its vCPUs as cores, because VMware's socket count means nothing on Proxmox. Tick **Keep the source's CPU socket layout** only for software licensed per socket; NUMA is then turned on. The checks also warn when the target node's running vCPUs plus the new VM exceed 1.5× its threads, and stop above 3×.

### Known limits (v0.1)

- RDM, vSAN and SE-sparse disks are not supported yet. Disks must be flat VMDKs, which covers most VMFS and NFS datastores.
- All NICs go to one bridge (`--bridge`). Per-NIC mapping comes later.
- Guest network settings may change because the NIC model is different. Keeping the MAC (the default) helps with DHCP reservations and licensing.

## Roadmap

- Proxmox ↔ Hyper-V (`qemu-img` VHDX conversion, Gen1/Gen2 mapping, SMB/SCP transfer)
- VMware ↔ Hyper-V
- Optional VirtIO driver injection with `virt-v2v`
- Proxmox as a source

## License

Apache-2.0 © 2026 Quiet Byte. See `LICENSE` and `NOTICE`.

## Disclaimer

Ferry is free software from QuietByte, provided "as is" without warranty of any kind, as the Apache-2.0 licence
says. QuietByte accepts no responsibility for data loss, downtime or any other damage caused by using Ferry. Before
you migrate or change a VM, test on a clone first and keep a backup you have checked. Ferry shows this notice in every
confirmation before it changes anything.
