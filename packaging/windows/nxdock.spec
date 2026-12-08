# PyInstaller: сборка NX Dock для Windows в среде MSYS2 UCRT64 (см. build.sh).
# ruff: noqa
import os

from PyInstaller.utils.hooks import collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

a = Analysis(
    [os.path.join(SPECPATH, "launcher.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "nxdock", "data"), os.path.join("nxdock", "data"))],
    hiddenimports=["nxdock.app", "nxdock.core.wpd", "nxdock.core.mtp_client"]
    + collect_submodules("comtypes", filter=lambda name: ".test" not in name),
    hooksconfig={
        "gi": {
            "module-versions": {"Gtk": "4.0", "Gdk": "4.0", "Gsk": "4.0", "Adw": "1"},
            "icons": ["Adwaita", "hicolor"],
            "themes": ["Adwaita"],
            "languages": ["ru", "en"],
        },
    },
    excludes=["tkinter", "unittest", "pydoc", "test"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [("X utf8_mode=1", None, "OPTION")],  # UTF-8 вместо cp1251/cp1252 по умолчанию
    exclude_binaries=True,
    name="NX Dock",
    icon=os.path.join(SPECPATH, "nxdock.ico"),
    console=False,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="NX Dock", upx=False)
