#!/usr/bin/env bash
# Adds Ferry to your applications menu (current user only).
# Run once after `pip install -e .` inside the project's .venv.
set -euo pipefail
cd "$(dirname "$0")/.."
BIN="$(pwd)/.venv/bin/ferry"
[ -x "$BIN" ] || { echo "Install first: python3 -m venv .venv && .venv/bin/pip install -e ."; exit 1; }
mkdir -p ~/.local/share/applications ~/.local/share/icons/hicolor/scalable/apps
cp assets/ferry-icon.svg ~/.local/share/icons/hicolor/scalable/apps/ferry.svg
sed "s|^Exec=ferry|Exec=$BIN|" packaging/ferry.desktop > ~/.local/share/applications/ferry.desktop
update-desktop-database ~/.local/share/applications 2>/dev/null || true
gtk-update-icon-cache -q ~/.local/share/icons/hicolor 2>/dev/null || true
echo "Ferry added to your applications menu."
