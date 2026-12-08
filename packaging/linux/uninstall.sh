#!/usr/bin/env bash
# Удаление NX Dock. Настройки (~/.config/nxdock) и резервные копии
# (~/Документы/NX Dock) не удаляются.
set -euo pipefail

APP_ID="io.github.nxdock.NXDock"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"

rm -rf "$DATA_HOME/nxdock/app"
rm -f "$HOME/.local/bin/nxdock"
rm -f "$DATA_HOME/applications/$APP_ID.desktop"
rm -f "$DATA_HOME/icons/hicolor/scalable/apps/$APP_ID.svg"
update-desktop-database "$DATA_HOME/applications" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true

echo "NX Dock удалён. Настройки и резервные копии сохранены."
