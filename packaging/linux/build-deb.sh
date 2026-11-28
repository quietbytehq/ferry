#!/usr/bin/env bash
# Build ferry_<version>_amd64.deb from the PyInstaller output in dist/Ferry.
set -euo pipefail
VERSION="${1:?usage: build-deb.sh VERSION}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PKG="$(mktemp -d)/ferry_${VERSION}_amd64"
mkdir -p "$PKG/DEBIAN" "$PKG/opt" "$PKG/usr/bin" "$PKG/usr/share/applications" "$PKG/usr/share/icons/hicolor/scalable/apps"
cp -a "$ROOT/dist/Ferry" "$PKG/opt/ferry"
ln -s /opt/ferry/Ferry "$PKG/usr/bin/ferry"
sed "s|^Exec=.*|Exec=/opt/ferry/Ferry|" "$ROOT/packaging/ferry.desktop" > "$PKG/usr/share/applications/ferry.desktop"
cp "$ROOT/assets/ferry-icon.svg" "$PKG/usr/share/icons/hicolor/scalable/apps/ferry.svg"
for s in 48 64 128 256 512; do
  mkdir -p "$PKG/usr/share/icons/hicolor/${s}x${s}/apps"
  cp "$ROOT/assets/ferry-$s.png" "$PKG/usr/share/icons/hicolor/${s}x${s}/apps/ferry.png"
done
cat > "$PKG/DEBIAN/control" <<CTRL
Package: ferry
Version: ${VERSION}
Architecture: amd64
Maintainer: Quiet Byte <quietbyte.2026@gmail.com>
Depends: openssh-client, libxcb-cursor0, libxkbcommon-x11-0, libegl1, libgl1, libfontconfig1, libdbus-1-3
Section: admin
Priority: optional
Homepage: https://github.com/quietbytehq/ferry
Description: Migrate VMs between VMware, Proxmox VE and Hyper-V
 Ferry moves virtual machines from VMware ESX/ESXi (including ESX 3.x)
 to Proxmox VE or Hyper-V, checks space and resources on both sides first,
 and verifies every disk after the copy.
CTRL
dpkg-deb --build --root-owner-group "$PKG" "$ROOT/dist/ferry_${VERSION}_amd64.deb"
