#!/usr/bin/env bash
# Установка NX Dock для текущего пользователя (без sudo):
#   ~/.local/share/nxdock/app   — код приложения
#   ~/.local/bin/nxdock         — команда запуска
#   ~/.local/share/applications/…      — значок в меню приложений
set -euo pipefail

APP_ID="io.github.nxdock.NXDock"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_HOME/nxdock/app"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_DIR="$DATA_HOME/icons/hicolor/scalable/apps"

echo "→ Проверка зависимостей…"
if ! python3 - <<'EOF' 2>/dev/null
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 7)
EOF
then
    echo "✗ Не найдены GTK 4 / libadwaita ≥ 1.7. Установите их командой:"
    echo "    sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1"
    exit 1
fi

# Прежняя версия называлась SwitchManager — убираем её ярлык и команду.
# Настройки и резервные копии NX Dock перенесёт сам при первом запуске.
OLD_ID="io.github.switchmanager.SwitchManager"
if [ -e "$DATA_HOME/applications/$OLD_ID.desktop" ] || [ -e "$BIN_DIR/switchmanager" ]; then
    echo "→ Удаление прежней версии (SwitchManager)"
    rm -rf "$DATA_HOME/switchmanager/app"
    rm -f "$BIN_DIR/switchmanager" "$DATA_HOME/applications/$OLD_ID.desktop" \
          "$ICON_DIR/$OLD_ID.svg"
fi

echo "→ Копирование приложения в $APP_DIR"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR"
cp -r "$SRC_DIR/nxdock" "$APP_DIR/"
find "$APP_DIR" -name "__pycache__" -type d -prune -exec rm -rf {} +

echo "→ Команда запуска $BIN_DIR/nxdock"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/nxdock" <<EOF
#!/usr/bin/env bash
cd "$APP_DIR" && exec python3 -m nxdock "\$@"
EOF
chmod +x "$BIN_DIR/nxdock"

echo "→ Значок и ярлык в меню приложений"
mkdir -p "$ICON_DIR" "$DESKTOP_DIR"
cp "$SRC_DIR/nxdock/data/icons/$APP_ID.svg" "$ICON_DIR/$APP_ID.svg"
cat > "$DESKTOP_DIR/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=NX Dock
GenericName=Менеджер Nintendo Switch
Comment=Файлы SD, моды и читы, сохранения, homebrew, бэкапы и обновление Ultra NX по FTP (DBI)
Exec=$BIN_DIR/nxdock
Icon=$APP_ID
Terminal=false
Categories=Network;FileTransfer;
Keywords=Switch;Nintendo;DBI;FTP;Atmosphere;mods;cheats;homebrew;UltraNX;моды;читы;сохранения;
StartupNotify=true
StartupWMClass=$APP_ID
X-GNOME-UsesNotifications=true
EOF

update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true

echo "Готово! NX Dock появился в меню приложений."
echo "Запуск из терминала: nxdock"
