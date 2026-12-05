"""Homebrew-приложения (.nro) и оверлеи Tesla/Ultrahand (.ovl) на SD-карте.

Название, автор, версия и иконка берутся из ассетов NRO (NACP + JPEG) —
читаются только нужные фрагменты файла, а не весь файл.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import struct
import tempfile
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .ftp_client import FtpClient, FtpError, RemoteEntry
from .github import Asset, Release, normalize_version, version_key
from .paths import CACHE_DIR, rjoin, rname, rparent

META_DIR = CACHE_DIR / "homebrew"
META_FILE = META_DIR / "meta.json"
NACP_SIZE = 0x4000
FIRST_READ = 256 * 1024
_meta_lock = threading.Lock()


@dataclass
class NroInfo:
    name: str = ""
    author: str = ""
    version: str = ""
    icon: str = ""          # путь к кэшированной иконке


@dataclass
class HomebrewApp:
    path: str
    size: int
    kind: str               # "app" | "overlay"
    info: NroInfo = field(default_factory=NroInfo)
    catalog: "CatalogEntry | None" = None

    @property
    def filename(self) -> str:
        return rname(self.path)

    @property
    def display_name(self) -> str:
        return self.info.name or self.filename.rsplit(".", 1)[0]


# ---------------------------------------------------------------- разбор NRO

def parse_nro_size(head: bytes) -> int | None:
    if len(head) < 0x20 or head[0x10:0x14] != b"NRO0":
        return None
    return struct.unpack_from("<I", head, 0x18)[0]


def parse_asset_header(data: bytes) -> tuple[tuple[int, int], tuple[int, int]] | None:
    if len(data) < 0x38 or data[:4] != b"ASET":
        return None
    icon_off, icon_size, nacp_off, nacp_size = struct.unpack_from("<QQQQ", data, 8)
    return (icon_off, icon_size), (nacp_off, nacp_size)


def _cstr(b: bytes) -> str:
    return b.split(b"\0", 1)[0].decode("utf-8", "replace").strip()


def parse_nacp(nacp: bytes) -> tuple[str, str, str]:
    """(название, автор, версия). Язык: английский, иначе первый заполненный."""
    if len(nacp) < 0x3070:
        return "", "", ""
    name = author = ""
    for lang in (0, 1, 11) + tuple(range(16)):
        base = lang * 0x300
        n = _cstr(nacp[base:base + 0x200])
        if n:
            name, author = n, _cstr(nacp[base + 0x200:base + 0x300])
            break
    version = _cstr(nacp[0x3060:0x3070])
    return name, author, version


def read_nro_info(client: FtpClient, path: str, file_size: int, icon_dest: Path) -> NroInfo:
    """Прочитать NACP и иконку частями (2–3 запроса вместо скачивания файла)."""
    head = client.read_range(path, 0, 0x20)
    nro_size = parse_nro_size(head)
    if nro_size is None or nro_size + 0x38 > file_size:
        return NroInfo()
    block = client.read_range(path, nro_size, min(FIRST_READ, file_size - nro_size))
    hdr = parse_asset_header(block)
    if hdr is None:
        return NroInfo()
    (icon_off, icon_size), (nacp_off, nacp_size) = hdr
    end = max(icon_off + icon_size, nacp_off + nacp_size)
    if end > len(block):
        if nro_size + end > file_size or end > 4 * 1024 * 1024:
            return NroInfo()
        block = client.read_range(path, nro_size, end)
    info = NroInfo()
    if nacp_size >= 0x3070:
        info.name, info.author, info.version = parse_nacp(block[nacp_off:nacp_off + nacp_size])
    if icon_size and block[icon_off:icon_off + 2] == b"\xff\xd8":  # JPEG
        icon_dest.parent.mkdir(parents=True, exist_ok=True)
        icon_dest.write_bytes(block[icon_off:icon_off + icon_size])
        info.icon = str(icon_dest)
    return info


def _meta_key(path: str, size: int) -> str:
    return f"{path}|{size}"


def _load_meta() -> dict:
    try:
        return json.loads(META_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def cached_info(path: str, size: int) -> NroInfo | None:
    with _meta_lock:
        raw = _load_meta().get(_meta_key(path, size))
    if raw is None:
        return None
    info = NroInfo(**raw)
    if info.icon and not Path(info.icon).exists():
        return None
    return info


def store_info(path: str, size: int, info: NroInfo) -> None:
    with _meta_lock:
        meta = _load_meta()
        meta[_meta_key(path, size)] = info.__dict__
        META_DIR.mkdir(parents=True, exist_ok=True)
        tmp = META_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        tmp.replace(META_FILE)


def load_info(client: FtpClient, app: HomebrewApp) -> NroInfo:
    info = cached_info(app.path, app.size)
    if info is not None:
        return info
    icon = META_DIR / (hashlib.sha1(_meta_key(app.path, app.size).encode()).hexdigest() + ".jpg")
    try:
        info = read_nro_info(client, app.path, app.size, icon)
    except FtpError:
        raise
    except Exception:  # noqa: BLE001 — нестандартный файл
        info = NroInfo()
    store_info(app.path, app.size, info)
    return info


# ---------------------------------------------------------------- список на SD

def list_homebrew(client: FtpClient, sd_root: str) -> list[HomebrewApp]:
    switch = rjoin(sd_root, "switch")
    apps: list[HomebrewApp] = []

    def listing(path: str) -> list[RemoteEntry]:
        try:
            return client.list_dir(path)
        except Exception as exc:  # noqa: BLE001
            if "550" in str(exc):
                return []
            raise

    for e in listing(switch):
        if e.is_dir and e.name == ".overlays":
            apps += [HomebrewApp(o.path, o.size, "overlay") for o in listing(e.path)
                     if not o.is_dir and o.name.lower().endswith(".ovl")]
        elif e.is_dir and not e.name.startswith("."):
            apps += [HomebrewApp(f.path, f.size, "app") for f in listing(e.path)
                     if not f.is_dir and f.name.lower().endswith(".nro")]
        elif not e.is_dir and e.name.lower().endswith(".nro"):
            apps.append(HomebrewApp(e.path, e.size, "app"))
    for a in apps:
        a.info = cached_info(a.path, a.size) or NroInfo()
        a.catalog = match_catalog(a)
    apps.sort(key=lambda a: (a.kind, a.display_name.lower()))
    return apps


# ---------------------------------------------------------------- каталог обновлений

@dataclass
class CatalogEntry:
    title: str
    repo: str
    asset: str                     # имя файла в релизе (.nro / .ovl / .zip)
    names: tuple[str, ...]         # как приложение называется в NACP или имени файла
    inner: str = ""                # имя файла внутри ZIP


CATALOG = [
    CatalogEntry("DBI", "rashevskyv/dbi", "DBI.nro", ("dbi",)),
    CatalogEntry("JKSV", "J-D-K/JKSV", "JKSV.nro", ("jksv",)),
    CatalogEntry("Goldleaf", "XorTroll/Goldleaf", "Goldleaf.nro", ("goldleaf",)),
    CatalogEntry("NX-Shell", "joel16/NX-Shell", "NX-Shell.nro", ("nxshell",)),
    CatalogEntry("Homebrew App Store", "fortheusers/hb-appstore", "appstore.nro",
                 ("appstore", "hbappstore", "homebrewappstore")),
    CatalogEntry("AIO Switch Updater", "HamletDuFromage/aio-switch-updater",
                 "aio-switch-updater.zip", ("aioswitchupdater",), "aio-switch-updater.nro"),
    CatalogEntry("Checkpoint", "BernardoGiordano/Checkpoint", "Checkpoint.nro", ("checkpoint",)),
    CatalogEntry("ftpd", "mtheall/ftpd", "ftpd.nro", ("ftpd", "ftpdpro")),
    CatalogEntry("Moonlight", "XITRIX/Moonlight-Switch", "Moonlight-Switch.nro",
                 ("moonlight", "moonlightswitch")),
    CatalogEntry("NXThemes Installer", "exelix11/SwitchThemeInjector", "NXThemesInstaller.nro",
                 ("nxthemesinstaller",)),
    CatalogEntry("nxdumptool", "DarkMatterCore/nxdumptool", "nxdumptool.nro", ("nxdumptool",)),
    CatalogEntry("EdiZon", "WerWolv/EdiZon", "EdiZon.nro", ("edizon",)),
    CatalogEntry("EdiZon Overlay", "WerWolv/EdiZon", "ovlEdiZon.ovl", ("ovledizon",)),
    CatalogEntry("Ultrahand Overlay", "ppkantorski/Ultrahand-Overlay", "ovlmenu.ovl",
                 ("ultrahand", "ovlmenu")),
    CatalogEntry("Status Monitor", "ppkantorski/Status-Monitor-Overlay",
                 "Status-Monitor-Overlay.ovl", ("statusmonitor", "statusmonitoroverlay")),
]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def match_catalog(app: HomebrewApp) -> CatalogEntry | None:
    ext = app.filename.rsplit(".", 1)[-1].lower()
    keys = {_key(app.filename.rsplit(".", 1)[0])}
    if app.info.name:
        keys.add(_key(app.info.name))
    for entry in CATALOG:
        target_ext = (entry.inner or entry.asset).rsplit(".", 1)[-1].lower()
        if target_ext == ext and keys & set(entry.names):
            return entry
    return None


def release_version(rel: Release) -> str:
    return rel.tag.lstrip("vV") or rel.name


def is_update(app: HomebrewApp, rel: Release) -> bool:
    """Новее ли релиз установленной версии (если текущая неизвестна — предлагаем)."""
    if not app.info.version:
        return True
    cur, new = version_key(app.info.version), version_key(release_version(rel))
    if cur and new:
        return new > cur  # 912ru не «новее» 921
    return normalize_version(app.info.version) != normalize_version(release_version(rel))


def find_asset(entry: CatalogEntry, rel: Release) -> Asset | None:
    return rel.asset(lambda n: n.lower() == entry.asset.lower())


def extract_update(entry: CatalogEntry, downloaded: Path) -> Path:
    """Готовый к загрузке файл (из ZIP достаётся нужный .nro) с проверкой формата."""
    if entry.inner:
        with zipfile.ZipFile(downloaded) as zf:
            member = next((m for m in zf.namelist()
                           if rname("/" + m).lower() == entry.inner.lower()), None)
            if member is None:
                raise FtpError(f"В архиве нет {entry.inner}")
            out = Path(tempfile.mkdtemp(prefix="nxdock-hb-")) / entry.inner
            with zf.open(member) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)
        result = out
    else:
        result = downloaded
    with open(result, "rb") as fh:
        head = fh.read(0x20)
    if parse_nro_size(head) is None:
        raise FtpError(f"{result.name} не похож на приложение Switch (нет заголовка NRO)")
    return result


def backups_dir(base: Path, app: HomebrewApp) -> Path:
    stem = re.sub(r'[<>:"/\\|?*]', "_", app.filename)
    return base / "Homebrew" / stem


def list_app_backups(base: Path, app: HomebrewApp) -> list[Path]:
    root = backups_dir(base, app)
    if not root.is_dir():
        return []
    found = [p / app.filename for p in root.iterdir() if (p / app.filename).is_file()]
    return sorted(found, key=lambda p: p.parent.name, reverse=True)


def remote_dir(app: HomebrewApp) -> str:
    return rparent(app.path)
