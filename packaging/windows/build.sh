#!/usr/bin/env bash
# Сборка NX Dock для Windows. Запускать в оболочке MSYS2 UCRT64 из корня проекта:
#   packaging/windows/build.sh
# Результат: dist/NX Dock/ (переносная папка) и dist/NX-Dock-<версия>-setup.exe.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
P=mingw-w64-ucrt-x86_64

if [[ "${SKIP_DEPS:-}" != 1 ]]; then
    pacman -S --needed --noconfirm \
        $P-gtk4 $P-libadwaita $P-python $P-python-gobject \
        $P-pyinstaller $P-pyinstaller-hooks-contrib $P-librsvg
fi

# comtypes — USB (MTP) через Windows Portable Devices.
python -m pip install --break-system-packages --quiet comtypes
# Обёртки библиотек типов WPD создаются заранее и попадают в сборку.
python -c "import comtypes.client as c; c.GetModule('portabledeviceapi.dll'); c.GetModule('portabledevicetypes.dll')"

VERSION=$(python -c "import nxdock; print(nxdock.VERSION)")
echo "→ NX Dock $VERSION"

rm -rf build "dist/NX Dock"
python -m PyInstaller --noconfirm --clean packaging/windows/nxdock.spec

ISCC=$(command -v iscc || true)
[[ -z "$ISCC" && -x "/c/Program Files (x86)/Inno Setup 6/ISCC.exe" ]] && ISCC="/c/Program Files (x86)/Inno Setup 6/ISCC.exe"
if [[ -n "$ISCC" ]]; then
    "$ISCC" //Q "//DAppVersion=$VERSION" packaging/windows/installer.iss
    echo "✓ dist/NX-Dock-$VERSION-setup.exe"
else
    echo "Inno Setup не найден — собрана только папка dist/NX Dock"
fi
