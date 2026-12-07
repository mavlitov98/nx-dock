"""Магазин homebrew: каталог fortheusers (тот же, что у HB App Store на консоли).

Пакет — ZIP со структурой SD-карты и файлом manifest.install:
    U: switch/app/app.nro   — положить, заменив существующий файл;
    G: config/app/cfg.ini   — положить, только если файла ещё нет (настройки пользователя).
Установленные пакеты записываются туда же, где их ведёт HB App Store
(switch/appstore/.get/packages/<имя>/), — магазины на ПК и на консоли видят одно и то же.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import VERSION
from .ftp_client import Cancelled, FtpClient, FtpError
from .github import version_key
from .paths import CACHE_DIR, rjoin, rparent
from .transfers import FileOp

BASE_URL = "https://switch.cdn.fortheusers.org"
REPO_URL = f"{BASE_URL}/repo.json"
USER_AGENT = f"NXDock/{VERSION}"
STORE_DIR = CACHE_DIR / "store"
REPO_CACHE = STORE_DIR / "repo.json"
REPO_TTL = 6 * 3600
GET_DIR = "switch/appstore/.get/packages"  # учёт установленных пакетов HB App Store

CATEGORIES = {
    "tool": "Инструменты", "game": "Игры", "emu": "Эмуляторы", "advanced": "Продвинутые",
    "theme": "Темы",
}
OTHER_CATEGORY = "Разное"

# Папки, которые не удаляем даже пустыми: их создают сама прошивка и другие программы.
PROTECTED_DIRS = {"switch", "switch/.overlays", "atmosphere", "atmosphere/contents", "config",
                  "bootloader", "switch/appstore", "switch/appstore/.get",
                  "switch/appstore/.get/packages"}


@dataclass
class StorePackage:
    name: str
    title: str
    author: str
    version: str
    category: str
    description: str
    details: str
    changelog: str
    binary: str           # путь к .nro от корня SD или «none» (оверлеи, модули)
    url: str              # страница проекта
    license: str
    size_kb: int          # архив
    extracted_kb: int     # на SD-карте
    md5: str
    updated: str          # дд/мм/гггг
    downloads: int
    screens: int = 0      # снимков экрана на сервере (0 — только картинка пакета)

    @property
    def category_title(self) -> str:
        return CATEGORIES.get(self.category, OTHER_CATEGORY)

    @property
    def icon_url(self) -> str:
        return f"{BASE_URL}/packages/{self.name}/icon.png"

    @property
    def screen_url(self) -> str:
        return f"{BASE_URL}/packages/{self.name}/screen.png"

    @property
    def zip_url(self) -> str:
        return f"{BASE_URL}/zips/{self.name}.zip"

    @property
    def updated_key(self) -> tuple[int, int, int]:
        try:
            d, m, y = (int(x) for x in self.updated.split("/"))
            return y, m, d
        except ValueError:
            return 0, 0, 0


def _text(v: object) -> str:
    # В каталоге переносы строк записаны как «\n» буквально.
    return str(v or "").replace("\\n", "\n").strip()


def _parse(d: dict) -> StorePackage:
    return StorePackage(
        name=str(d.get("name", "")), title=_text(d.get("title")) or str(d.get("name", "")),
        author=_text(d.get("author")), version=_text(d.get("version")),
        category=str(d.get("category", "")), description=_text(d.get("description")),
        details=_text(d.get("details")), changelog=_text(d.get("changelog")),
        binary=str(d.get("binary") or "none"), url=str(d.get("url") or ""),
        license=_text(d.get("license")), size_kb=int(d.get("filesize") or 0),
        extracted_kb=int(d.get("extracted") or 0), md5=str(d.get("md5") or "").lower(),
        updated=str(d.get("updated") or ""), downloads=int(d.get("app_dls") or 0),
        screens=int(d.get("screens") or 0))


def _get(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_catalog(max_age: int = REPO_TTL) -> list[StorePackage]:
    """Каталог пакетов. Кэшируется на диске; без интернета — последняя сохранённая копия."""
    fresh = REPO_CACHE.exists() and time.time() - REPO_CACHE.stat().st_mtime < max_age
    if not fresh:
        try:
            with _get(REPO_URL) as resp:
                data = resp.read()
            json.loads(data)  # не сохраняем испорченный ответ
            STORE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = REPO_CACHE.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(REPO_CACHE)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            if not REPO_CACHE.exists():
                raise FtpError(f"Каталог магазина недоступен: {exc}") from exc
    raw = json.loads(REPO_CACHE.read_text(encoding="utf-8"))
    return [_parse(d) for d in raw.get("packages", []) if d.get("name")]


# ---------------------------------------------------------------- картинки

_images = ThreadPoolExecutor(max_workers=6, thread_name_prefix="store-img")
_image_lock = threading.Lock()


def image_path(pkg: StorePackage, kind: str = "icon") -> Path:
    return STORE_DIR / "images" / f"{pkg.name}-{kind}-{pkg.version}.png"


def fetch_image(pkg: StorePackage, kind: str, on_done: Callable[[Path | None], None]) -> None:
    """Скачать иконку («icon», 256×150) или снимок экрана («screen») в фоне, с кэшем.

    on_done вызывается в рабочем потоке — оборачивайте в GLib.idle_add.
    """
    dest = image_path(pkg, kind)
    if dest.exists():
        on_done(dest)
        return

    def work() -> None:
        try:
            with _get(pkg.icon_url if kind == "icon" else pkg.screen_url, 20) as resp:
                data = resp.read()
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(f".{threading.get_ident()}.part")
            tmp.write_bytes(data)
            tmp.replace(dest)
            on_done(dest)
        except (urllib.error.URLError, OSError):
            on_done(None)

    _images.submit(work)


# ---------------------------------------------------------------- скачивание

def download_zip(pkg: StorePackage, progress: Callable[[int, int], None] | None = None,
                 cancel: threading.Event | None = None) -> Path:
    """Скачать архив пакета и проверить MD5 из каталога. Готовый архив не качается заново."""
    dest = STORE_DIR / "zips" / f"{pkg.name}-{pkg.version}.zip"
    if dest.exists() and pkg.md5 and _md5(dest) == pkg.md5:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h = hashlib.md5()
    try:
        with _get(pkg.zip_url, 60) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or pkg.size_kb * 1024)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                block = resp.read(256 * 1024)
                if not block:
                    break
                fh.write(block)
                h.update(block)
                done += len(block)
                if progress:
                    progress(done, total)
    except Cancelled:
        part.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise FtpError(f"Не удалось скачать {pkg.title}: {exc}") from exc
    if pkg.md5 and h.hexdigest() != pkg.md5:
        part.unlink(missing_ok=True)
        raise FtpError(f"Контрольная сумма {pkg.title} не совпала — архив повреждён. "
                       "Попробуйте ещё раз позже.")
    part.replace(dest)
    return dest


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def parse_manifest(text: str) -> list[tuple[str, str]]:
    """[(режим, путь от корня SD)] из manifest.install."""
    out = []
    for line in text.splitlines():
        mode, sep, path = line.partition(":")
        path = path.strip().lstrip("/")
        if sep and path and mode.strip():
            out.append((mode.strip().upper(), path))
    return out


def extract_package(archive: Path, dest: Path) -> list[tuple[str, str]]:
    """Распаковать архив в dest; вернуть манифест (без манифеста — все файлы архива)."""
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest.resolve())):
                raise FtpError(f"Небезопасный путь в архиве: {info.filename}")
        zf.extractall(dest)
        names = {i.filename for i in zf.infolist() if not i.is_dir()}
    manifest_file = dest / "manifest.install"
    if manifest_file.exists():
        entries = parse_manifest(manifest_file.read_text(encoding="utf-8", errors="replace"))
    else:
        entries = [("U", n) for n in sorted(names) if n not in ("info.json",)]
    # Только файлы, которые действительно есть в архиве.
    return [(m, p) for m, p in entries if (dest / p).is_file()]


# ---------------------------------------------------------------- на консоли

def _exists(client: FtpClient, path: str, cache: dict[str, set[str]]) -> bool:
    parent = rparent(path)
    if parent not in cache:
        try:
            cache[parent] = {e.name for e in client.list_dir(parent)}
        except Exception:  # noqa: BLE001 — папки нет
            cache[parent] = set()
    return path.rsplit("/", 1)[-1] in cache[parent]


def installed_versions(client: FtpClient, sd_root: str) -> dict[str, str]:
    """Пакеты, установленные через магазин (здесь или в HB App Store): имя → версия."""
    base = rjoin(sd_root, GET_DIR)
    try:
        dirs = [e for e in client.list_dir(base) if e.is_dir]
    except Exception:  # noqa: BLE001 — магазином ещё ничего не ставили
        return {}
    out: dict[str, str] = {}
    for e in dirs:
        version = ""
        try:
            info = json.loads(client.read_bytes(rjoin(e.path, "info.json"), 256 * 1024))
            version = str(info.get("version") or "")
        except Exception:  # noqa: BLE001
            pass
        out[e.name] = version
    return out


def installed_manifest(client: FtpClient, sd_root: str, name: str) -> list[tuple[str, str]]:
    path = rjoin(sd_root, GET_DIR, name, "manifest.install")
    return parse_manifest(client.read_bytes(path, 1024 * 1024).decode("utf-8", "replace"))


def plan_install(client: FtpClient, sd_root: str, pkg: StorePackage, extracted: Path,
                 entries: list[tuple[str, str]]):
    """Операции загрузки: файлы пакета и запись об установке для HB App Store."""
    listing: dict[str, set[str]] = {}
    ops: list[FileOp] = []
    dirs: set[str] = set()
    for mode, rel in entries:
        dst = rjoin(sd_root, rel)
        if mode == "G" and _exists(client, dst, listing):
            continue  # файл пользователя (настройки) не трогаем
        src = extracted / rel
        ops.append(FileOp(str(src), dst, src.stat().st_size))
        dirs.add(rparent(dst))

    record = rjoin(sd_root, GET_DIR, pkg.name)
    manifest = extracted / "manifest.install"
    if not manifest.exists():
        manifest.write_text("".join(f"{m}: {p}\n" for m, p in entries), encoding="utf-8")
    info = extracted / "info.json"
    if not info.exists():
        info.write_text(json.dumps({"title": pkg.title, "author": pkg.author,
                                    "version": pkg.version, "category": pkg.category,
                                    "description": pkg.description}, ensure_ascii=False),
                        encoding="utf-8")
    for f in (manifest, info):
        ops.append(FileOp(str(f), rjoin(record, f.name), f.stat().st_size))
    dirs.add(record)
    return sorted(dirs), ops


def uninstall(client: FtpClient, sd_root: str, name: str) -> int:
    """Удалить файлы пакета по его манифесту на консоли. Возвращает число удалённых файлов."""
    entries = installed_manifest(client, sd_root, name)
    removed = 0
    parents: set[str] = set()
    for _mode, rel in entries:
        try:
            client.delete_file(rjoin(sd_root, rel))
            removed += 1
        except Exception:  # noqa: BLE001 — файла уже нет
            pass
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        while parent and parent not in PROTECTED_DIRS:
            parents.add(parent)
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
    record = rjoin(sd_root, GET_DIR, name)
    for f in ("manifest.install", "info.json"):
        try:
            client.delete_file(rjoin(record, f))
        except Exception:  # noqa: BLE001
            pass
    parents.add(f"{GET_DIR}/{name}")
    # Опустевшие папки пакета — от самых глубоких; непустые сервер удалить не даст.
    for rel in sorted(parents, key=lambda p: p.count("/"), reverse=True):
        try:
            client.rmdir(rjoin(sd_root, rel))
        except Exception:  # noqa: BLE001
            pass
    return removed


def is_newer(available: str, installed: str) -> bool:
    if not installed or not available or installed == available:
        return False
    a, b = version_key(available), version_key(installed)
    return bool(a) and bool(b) and a > b
