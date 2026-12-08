"""Пути приложения (XDG; на Windows — AppData) и утилиты для удалённых POSIX-путей."""

from __future__ import annotations

import os
import posixpath
import sys
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"


def _usb_supported() -> bool:
    """USB (MTP): на Linux — GVfs, на Windows — Windows Portable Devices (нужен comtypes)."""
    if not IS_WINDOWS:
        return True
    import importlib.util
    return importlib.util.find_spec("comtypes") is not None


USB_SUPPORTED = _usb_supported()

PACKAGE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PACKAGE_DIR / "data"


def _xdg(var: str, default: str, win: tuple[str, str]) -> Path:
    """Папка приложения по XDG; на Windows по умолчанию — %APPDATA% / %LOCALAPPDATA%.

    Явно заданные XDG_* учитываются на любой системе (так тесты подменяют кэш).
    """
    value = os.environ.get(var)
    if value:
        return Path(value) / "nxdock"
    if IS_WINDOWS:
        win_var, sub = win
        base = os.environ.get(win_var)
        if base:
            return Path(base) / "NX Dock" / sub if sub else Path(base) / "NX Dock"
    return Path.home() / default / "nxdock"


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config", ("APPDATA", ""))
CACHE_DIR = _xdg("XDG_CACHE_HOME", ".cache", ("LOCALAPPDATA", "cache"))
USER_DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share", ("LOCALAPPDATA", "data"))


def default_backup_dir() -> Path:
    """Папка резервных копий по умолчанию: ~/Документы/NX Dock."""
    try:
        from gi.repository import GLib

        docs = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
    except Exception:  # noqa: BLE001 - GLib недоступен в тестах
        docs = None
    base = Path(docs) if docs else Path.home() / "Documents"
    return base / "NX Dock"


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, CACHE_DIR, USER_DATA_DIR, CACHE_DIR / "icons"):
        d.mkdir(parents=True, exist_ok=True)


# ---------- удалённые пути (всегда POSIX) ----------

def rjoin(*parts: str) -> str:
    path = posixpath.join(*parts)
    return rnorm(path)


def rnorm(path: str) -> str:
    if not path:
        return "/"
    path = posixpath.normpath("/" + path.lstrip("/"))
    return "/" if path in ("", ".") else path


def rparent(path: str) -> str:
    return rnorm(posixpath.dirname(rnorm(path)))


def rname(path: str) -> str:
    return posixpath.basename(rnorm(path)) or "/"


def plural(n: int, one: str, few: str, many: str) -> str:
    """«1 файл», «3 файла», «5 файлов» — число вместе со словом в нужной форме."""
    tail = abs(n) % 100
    if 11 <= tail <= 14:
        word = many
    elif tail % 10 == 1:
        word = one
    elif 2 <= tail % 10 <= 4:
        word = few
    else:
        word = many
    return f"{n} {word}"


def human_size(size: float | int | None) -> str:
    if size is None:
        return "—"
    size = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(size) < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}".replace(".", ",")
        size /= 1024
    return f"{size:.1f} ТБ"


def human_speed(bps: float) -> str:
    return human_size(bps) + "/с"


def human_eta(seconds: float | None) -> str:
    if seconds is None or seconds < 0 or seconds > 360000:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m:02d} мин"
    if m:
        return f"{m} мин {s:02d} с"
    return f"{s} с"
