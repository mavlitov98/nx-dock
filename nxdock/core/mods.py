"""Логика менеджера модов Atmosphere (atmosphere/contents/<TitleID>)."""

from __future__ import annotations

import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

from .ftp_client import FtpClient, RemoteEntry
from .paths import rjoin
from .titledb import is_title_id

CONTENTS_REL = "atmosphere/contents"
# Отключённые моды: Atmosphere эту папку не читает. Читы при отключении остаются на месте.
DISABLED_REL = "atmosphere/contents_disabled"
KEEP_ON_DISABLE = {"cheats"}

# Известные подпапки содержимого Atmosphere и их человекочитаемые названия.
KNOWN_PARTS = {
    "romfs": "RomFS",
    "exefs": "ExeFS",
    "exefs_patches": "Патчи ExeFS",
    "cheats": "Читы",
    "flags": "Флаги",
    "romfs.bin": "RomFS",
    "exefs.nsp": "Sysmodule",
}
MOD_MARKERS = {"romfs", "exefs", "cheats", "exefs_patches"}

# Популярные системные модули (sysmodules) — у них нет названия в базе игр.
KNOWN_SYSMODULES = {
    "00FF0000636C6BFF": "sys-clk",
    "0000000000534C56": "SaltyNX",
    "00FF747765616BFF": "sys-tweak",
    "00FF0000A53BB665": "SysDVR",
    "4200000000000010": "ldn_mitm",
    "420000000000000E": "sys-ftpd",
    "420000000000000B": "sys-patch",
    "420000000007E51A": "nx-ovlloader",
    "010000000000BD00": "MissionControl",
    "0100000000000352": "emuiibo",
    "690000000000000D": "sys-con",
    "0100000000000F12": "Fizeau",
}


def is_system_tid(tid: str) -> bool:
    """Title ID не игры: игры — 0100…, но 010000000000xxxx — системный диапазон."""
    t = tid.upper()
    return len(t) == 16 and (not t.startswith("01") or t.startswith("010000000000"))


def sysmodule_name(tid: str) -> str:
    """Имя системного модуля: из списка известных или из ASCII внутри Title ID ('clk')."""
    t = tid.upper()
    if t in KNOWN_SYSMODULES:
        return KNOWN_SYSMODULES[t]
    try:
        raw = bytes.fromhex(t)
    except ValueError:
        return "Системный модуль"
    text = "".join(chr(b) if 0x61 <= b <= 0x7A or 0x41 <= b <= 0x5A else " " for b in raw)
    words = [w for w in text.split() if len(w) >= 3]
    return f"Системный модуль «{words[0]}»" if words else "Системный модуль"


@dataclass
class ModTitle:
    title_id: str
    path: str                     # atmosphere/contents/<TID>
    name: str
    parts: list[str] = field(default_factory=list)
    is_known: bool = False
    disabled_path: str = ""       # atmosphere/contents_disabled/<TID>
    disabled_parts: list[str] = field(default_factory=list)

    @property
    def is_system(self) -> bool:
        """Системный модуль, а не мод игры: свой exefs.nsp или служебный Title ID."""
        if self.is_known:
            return False
        names = {p.lower() for p in self.parts + self.disabled_parts}
        return "exefs.nsp" in names or is_system_tid(self.title_id)

    @property
    def mod_parts(self) -> list[str]:
        """Части мода, которые можно отключить (всё, кроме читов)."""
        return [p for p in self.parts if p.lower() not in KEEP_ON_DISABLE]

    @property
    def has_toggle(self) -> bool:
        return bool(self.mod_parts or self.disabled_parts)

    @property
    def enabled(self) -> bool:
        return not self.disabled_parts

    @property
    def files_path(self) -> str:
        """Где лежат файлы мода: у отключённого — в contents_disabled (читы — на вкладке читов)."""
        return self.disabled_path if self.disabled_parts and not self.mod_parts else self.path

    @property
    def tags(self) -> list[str]:
        result = []
        for p in self.parts + self.disabled_parts:
            label = KNOWN_PARTS.get(p.lower())
            if label and label not in result:
                result.append(label)
        if not result and self.parts:
            result.append(f"{len(self.parts)} элем.")
        return result


def _list_or_empty(client: FtpClient, path: str) -> list[RemoteEntry]:
    try:
        return client.list_dir(path)
    except Exception as exc:  # noqa: BLE001
        if "550" in str(exc):
            return []  # папки ещё нет
        raise


def list_mod_titles(client: FtpClient, contents_path: str, name_of,
                    disabled_path: str | None = None) -> list[ModTitle]:
    found: dict[str, ModTitle] = {}

    def title_for(name: str) -> ModTitle:
        key = name.upper() if is_title_id(name) else name
        if key not in found:
            known_name = name_of(key) if is_title_id(key) else None
            found[key] = ModTitle(
                title_id=key, path=rjoin(contents_path, name),
                name=known_name or (name if not is_title_id(name) else "Неизвестная игра"),
                is_known=bool(known_name),
                disabled_path=rjoin(disabled_path, name) if disabled_path else "")
        return found[key]

    for e in _list_or_empty(client, contents_path):
        if e.is_dir:
            t = title_for(e.name)
            t.path = e.path
            try:
                t.parts = [c.name for c in client.list_dir(e.path)]
            except Exception:  # noqa: BLE001
                t.parts = []
    if disabled_path:
        for e in _list_or_empty(client, disabled_path):
            if e.is_dir:
                t = title_for(e.name)
                t.disabled_path = e.path
                try:
                    t.disabled_parts = [c.name for c in client.list_dir(e.path)]
                except Exception:  # noqa: BLE001
                    t.disabled_parts = []
    titles = list(found.values())
    for t in titles:
        if t.is_system and t.name == "Неизвестная игра":
            t.name = sysmodule_name(t.title_id)
    titles.sort(key=lambda t: (t.is_system, not t.is_known, t.name.lower()))
    return titles


def set_mod_enabled(client: FtpClient, title: ModTitle, enabled: bool) -> None:
    """Включить или отключить мод переносом папок (без повторной загрузки файлов).

    Сначала проверяются конфликты, чтобы ничего не перенести наполовину.
    """
    src_root, dst_root = ((title.disabled_path, title.path) if enabled
                          else (title.path, title.disabled_path))
    names = title.disabled_parts if enabled else title.mod_parts
    if not names:
        return
    existing = {e.name for e in _list_or_empty(client, dst_root)}
    clash = sorted(set(names) & existing)
    if clash:
        where = "включённом" if enabled else "отключённом"
        raise ModConflict(f"В {where} моде уже есть: {', '.join(clash)}. "
                          "Удалите лишнее или объедините файлы вручную.")
    client.makedirs(dst_root)
    moved: list[str] = []
    try:
        for n in names:
            client.rename(rjoin(src_root, n), rjoin(dst_root, n))
            moved.append(n)
    except Exception:
        for n in moved:  # откат: вернуть уже перенесённое
            try:
                client.rename(rjoin(dst_root, n), rjoin(src_root, n))
            except Exception:  # noqa: BLE001
                pass
        raise
    # Пустая папка игры больше не нужна.
    if not [e for e in _list_or_empty(client, src_root)]:
        try:
            client.rmdir(src_root)
        except Exception:  # noqa: BLE001
            pass


class ModConflict(Exception):
    pass


def package_files(pkg: "ModPackage", tid: str | None = None) -> dict[str, list[str]]:
    """Файлы пакета по Title ID: {TID: [путь относительно папки игры]}."""
    result: dict[str, list[str]] = {}

    def collect(base: Path, key: str) -> None:
        files = result.setdefault(key, [])
        for cur, _dirs, names in os.walk(base):
            for n in names:
                files.append(os.path.relpath(os.path.join(cur, n), base).replace(os.sep, "/"))

    if pkg.kind == PackageKind.TITLE and tid:
        for item in pkg.upload_items:
            if item.is_dir():
                for cur, _dirs, names in os.walk(item):
                    for n in names:
                        rel = os.path.relpath(os.path.join(cur, n), pkg.root)
                        result.setdefault(tid, []).append(rel.replace(os.sep, "/"))
            else:
                result.setdefault(tid, []).append(item.name)
    elif pkg.kind == PackageKind.CONTENTS:
        for item in pkg.upload_items:
            collect(item, item.name.upper())
    elif pkg.kind == PackageKind.SD_ROOT:
        atmo = next((c for c in pkg.upload_items if c.name.lower() == "atmosphere"), None)
        contents = next((c for c in _children(atmo) if c.name.lower() == "contents"), None) \
            if atmo else None
        for item in _children(contents) if contents else []:
            if item.is_dir() and is_title_id(item.name):
                collect(item, item.name.upper())
    return result


def find_conflicts(client: FtpClient, contents_path: str,
                   files: dict[str, list[str]]) -> dict[str, list[str]]:
    """Какие файлы пакета уже есть на консоли (их перезапишет установка)."""
    conflicts: dict[str, list[str]] = {}
    for tid, rels in files.items():
        base = rjoin(contents_path, tid)
        prefix = base.rstrip("/") + "/"
        try:
            existing = {e.path[len(prefix):] for e in client.walk_files(base) if not e.is_dir}
        except Exception as exc:  # noqa: BLE001
            if "550" in str(exc):
                continue
            raise
        lower = {p.lower(): p for p in existing}  # FAT32 на SD не различает регистр
        same = sorted(lower[r.lower()] for r in rels if r.lower() in lower)
        if same:
            conflicts[tid] = same
    return conflicts


# ---------------------------------------------------------------- анализ пакета мода

class PackageKind(Enum):
    SD_ROOT = "sd_root"        # содержит atmosphere/contents/<TID>/…
    CONTENTS = "contents"      # содержит <TID>/romfs …
    TITLE = "title"            # содержит romfs / exefs напрямую — нужен Title ID
    UNKNOWN = "unknown"


@dataclass
class ModPackage:
    kind: PackageKind
    root: Path                       # папка, из которой берём содержимое
    upload_items: list[Path]         # что загрузить
    title_ids: list[str]             # найденные Title ID
    temp_dir: str | None = None      # распакованный архив (удалить после установки)
    description: str = ""

    def cleanup(self) -> None:
        if self.temp_dir:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None


def _children(p: Path) -> list[Path]:
    try:
        return sorted(c for c in p.iterdir() if not c.name.startswith((".", "__MACOSX")))
    except OSError:
        return []


def _unwrap(root: Path) -> Path:
    """Архивы часто содержат одну папку-обёртку — заходим внутрь."""
    current = root
    for _ in range(3):
        kids = _children(current)
        if len(kids) == 1 and kids[0].is_dir() and kids[0].name.lower() not in (
                "atmosphere", "contents", *MOD_MARKERS) and not is_title_id(kids[0].name):
            current = kids[0]
        else:
            break
    return current


def analyze_package(source: str) -> ModPackage:
    """Определить структуру мода (папка или .zip)."""
    temp_dir = None
    src = Path(source)
    if src.is_file():
        if not zipfile.is_zipfile(src):
            raise ValueError("Поддерживаются папки и ZIP-архивы с модами")
        temp_dir = tempfile.mkdtemp(prefix="nxdock-mod-")
        with zipfile.ZipFile(src) as zf:
            dest = Path(temp_dir).resolve()
            for member in zf.infolist():
                target = (dest / member.filename).resolve()
                if not str(target).startswith(str(dest)):
                    raise ValueError("Архив содержит небезопасные пути")
            zf.extractall(dest)
        root = Path(temp_dir)
    elif src.is_dir():
        root = src
    else:
        raise FileNotFoundError(source)

    root = _unwrap(root)
    kids = _children(root)
    names = {c.name.lower(): c for c in kids}

    # 1) Структура от корня SD-карты: atmosphere/contents/<TID>
    if "atmosphere" in names:
        contents = names["atmosphere"] / "contents"
        if not contents.is_dir():
            contents = next((c for c in _children(names["atmosphere"])
                             if c.name.lower() == "contents"), contents)
        tids = [c.name.upper() for c in _children(contents) if is_title_id(c.name)]
        return ModPackage(PackageKind.SD_ROOT, root, kids, tids, temp_dir,
                          "Мод в структуре SD-карты — будет скопирован в корень SD")

    # 2) contents/<TID> или сразу <TID>
    if "contents" in names:
        root = names["contents"]
        kids = _children(root)
    tid_dirs = [c for c in kids if c.is_dir() and is_title_id(c.name)]
    if tid_dirs:
        return ModPackage(PackageKind.CONTENTS, root, tid_dirs, [c.name.upper() for c in tid_dirs],
                          temp_dir, "Мод для atmosphere/contents")

    # 3) romfs / exefs напрямую
    if MOD_MARKERS & set(names):
        return ModPackage(PackageKind.TITLE, root, kids, [], temp_dir,
                          "Мод без Title ID — выберите игру")

    # 4) Внутри одной из подпапок может быть romfs (например, «Mod name/romfs»)
    for c in kids:
        if c.is_dir() and MOD_MARKERS & {x.name.lower() for x in _children(c)}:
            return ModPackage(PackageKind.TITLE, c, _children(c), [], temp_dir,
                              "Мод без Title ID — выберите игру")

    return ModPackage(PackageKind.UNKNOWN, root, kids, [], temp_dir,
                      "Не удалось распознать структуру мода")


def backup_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")


def safe_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in bad or ord(ch) < 32 else ch for ch in name).strip(" .")
    return cleaned[:120] or "backup"


def list_local_backups(base: Path) -> list[Path]:
    if not base.is_dir():
        return []
    return sorted((p for p in base.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)


def dir_size(path: Path) -> int:
    total = 0
    for cur, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(cur, f))
            except OSError:
                pass
    return total


def remote_children(client: FtpClient, path: str) -> list[RemoteEntry]:
    return client.list_dir(path)
