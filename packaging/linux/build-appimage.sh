#!/usr/bin/env bash
# Build Ferry-<version>-x86_64.AppImage from dist/Ferry. Needs appimagetool on PATH.
set -euo pipefail
VERSION="${1:?usage: build-appimage.sh VERSION}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APPDIR="$(mktemp -d)/Ferry.AppDir"
mkdir -p "$APPDIR/usr"
cp -a "$ROOT/dist/Ferry" "$APPDIR/usr/ferry"
cp "$ROOT/assets/ferry-256.png" "$APPDIR/ferry.png"
sed "s|^Exec=.*|Exec=ferry|" "$ROOT/packaging/ferry.desktop" > "$APPDIR/ferry.desktop"
cat > "$APPDIR/AppRun" <<'RUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/ferry/Ferry" "$@"
RUN
chmod +x "$APPDIR/AppRun"
ARCH=x86_64 appimagetool --no-appstream "$APPDIR" "$ROOT/dist/Ferry-${VERSION}-x86_64.AppImage"
