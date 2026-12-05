"""Пути приложения (XDG) и утилиты для удалённых POSIX-путей."""

from __future__ import annotations

import os
import posixpath
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = PACKAGE_DIR / "data"


def _xdg(var: str, default: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / default


CONFIG_DIR = _xdg("XDG_CONFIG_HOME", ".config") / "nxdock"
CACHE_DIR = _xdg("XDG_CACHE_HOME", ".cache") / "nxdock"
USER_DATA_DIR = _xdg("XDG_DATA_HOME", ".local/share") / "nxdock"


def default_backup_dir() -> Path:
    """Папка резервных копий по умолчанию: ~/Документы/NX Dock."""
    try:
        from gi.repository import GLib

        docs = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOCUMENTS)
    except Exception:  # noqa: BLE001 - GLib недоступен в тестах
        docs = None
    base = Path(docs) if docs else Path.home() / "Documents"
    return base / "NX Dock"


LEGACY_NAME = "switchmanager"  # прежнее имя приложения (до 1.1)


def legacy_backup_dir() -> Path:
    return default_backup_dir().with_name("SwitchManager")


def migrate_legacy() -> None:
    """Перенести настройки, базу игр и кэш со старого имени приложения (SwitchManager).

    Переносится по одному элементу: папка нового имени уже может существовать
    (её создаёт install.sh). Код старой версии (app) не переносится.
    """
    import shutil

    for new in (CONFIG_DIR, USER_DATA_DIR, CACHE_DIR):
        old = new.with_name(LEGACY_NAME)
        if not old.is_dir():
            continue
        try:
            new.mkdir(parents=True, exist_ok=True)
            for item in old.iterdir():
                if item.name != "app" and not (new / item.name).exists():
                    shutil.move(str(item), str(new / item.name))
            shutil.rmtree(old / "app", ignore_errors=True)
            old.rmdir()  # только если опустела
        except OSError:
            pass


def ensure_dirs() -> None:
    migrate_legacy()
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
