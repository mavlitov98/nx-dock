"""Обновление сборки Ultra NX (https://github.com/Ultra-NX/UltraNX).

Обновление — это распаковка Ultra.zip в корень SD с заменой файлов. Чтобы это
было безопасно:

1. архив скачивается с GitHub и проверяется по SHA-256 из релиза, целостности ZIP
   и структуре (в корне должны быть atmosphere и bootloader);
2. перед заменой все файлы SD, которые архив перезапишет, копируются на ПК,
   а новые файлы и папки записываются в манифест;
3. настройки пользователя из preserve.txt сборки (hekate_ipl.ini,
   system_settings.ini и т. п.) по желанию не перезаписываются;
4. откат возвращает сохранённые файлы и удаляет добавленные обновлением.

Установленная версия читается из config/aio-switch-updater/custom_packs.json —
сборка сама записывает туда «[PACK] UltraNX <версия>».
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .ftp_client import FtpClient, FtpError
from .github import Release, download, latest_release, normalize_version
from .mods import backup_stamp
from .paths import CACHE_DIR, rjoin, rnorm
from .transfers import FileOp, TransferJob

REPO = "Ultra-NX/UltraNX"
ASSET = "Ultra.zip"
VERSION_FILE = "config/aio-switch-updater/custom_packs.json"
PRESERVE_FILE = "config/aio-switch-updater/preserve.txt"
REQUIRED_ROOT = {"atmosphere", "bootloader"}
WORK_DIR = CACHE_DIR / "ultranx"
MANIFEST = "manifest.json"
_VERSION_RE = re.compile(r"UltraNX\s+([0-9][\w.|+-]*)", re.IGNORECASE)


# ---------------------------------------------------------------- версии

def fetch_release(max_age: int = 30 * 60) -> Release:
    return latest_release(REPO, max_age)


def release_version(rel: Release) -> str:
    m = _VERSION_RE.search(rel.name or "")
    return m.group(1) if m else rel.tag


def version_from_packs(text: str) -> str | None:
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    keys: list[str] = []
    if isinstance(data, dict):
        for group in data.values():
            if isinstance(group, dict):
                keys += list(group.keys())
    for k in keys or [text]:
        m = _VERSION_RE.search(k)
        if m:
            return m.group(1)
    return None


def installed_version(client: FtpClient, sd_root: str) -> str | None:
    try:
        data = client.read_bytes(rjoin(sd_root, VERSION_FILE), 64 * 1024)
    except Exception as exc:  # noqa: BLE001
        if "550" in str(exc):
            return None
        raise
    return version_from_packs(data.decode("utf-8", "replace"))


def same_version(a: str | None, b: str | None) -> bool:
    return bool(a and b) and normalize_version(a) == normalize_version(b)


# ---------------------------------------------------------------- пакет

@dataclass
class Package:
    version: str
    root: Path                         # распакованный корень SD
    files: list[str]                   # относительные пути файлов
    dirs: list[str]                    # относительные пути папок
    preserve: set[str] = field(default_factory=set)
    size: int = 0
    work: Path | None = None           # папка версии в кэше (архив + распакованное)


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest = dest.resolve()
    for m in zf.infolist():
        target = (dest / m.filename).resolve()
        if target != dest and dest not in target.parents:
            raise FtpError("Архив содержит небезопасные пути — обновление остановлено.")
    zf.extractall(dest)


def _find_root(base: Path) -> Path:
    current = base
    for _ in range(3):
        names = {p.name.lower() for p in current.iterdir()}
        if REQUIRED_ROOT <= names:
            return current
        kids = [p for p in current.iterdir() if p.is_dir() and not p.name.startswith("__MACOSX")]
        if len(kids) != 1:
            break
        current = kids[0]
    raise FtpError("В архиве нет папок atmosphere и bootloader — это не сборка Ultra NX. "
                   "Обновление остановлено.")


def prepare(rel: Release, progress: Callable[[str, float], None],
            cancel: threading.Event | None = None) -> Package:
    """Скачать, проверить и распаковать архив релиза."""
    asset = rel.asset(lambda n: n.lower() == ASSET.lower()) or \
        rel.asset(lambda n: n.lower().endswith(".zip"))
    if asset is None:
        raise FtpError("В релизе нет архива Ultra.zip")
    version = release_version(rel)
    safe_tag = re.sub(r"[^\w.-]", "_", rel.tag or version)
    work = WORK_DIR / safe_tag
    zip_path = work / asset.name

    progress("Скачивание архива…", 0.0)
    download(asset, zip_path, lambda d, t: progress("Скачивание архива…", d / t if t else 0),
             cancel)
    progress("Проверка архива…", 1.0)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()
            if bad:
                raise FtpError(f"Архив повреждён ({bad}). Скачайте обновление заново.")
            extracted = work / "files"
            shutil.rmtree(extracted, ignore_errors=True)
            progress("Распаковка…", 1.0)
            _safe_extract(zf, extracted)
    except zipfile.BadZipFile as exc:
        zip_path.unlink(missing_ok=True)
        raise FtpError("Скачанный файл — не ZIP-архив. Попробуйте ещё раз.") from exc

    root = _find_root(extracted)
    files: list[str] = []
    dirs: list[str] = []
    size = 0
    for p in sorted(root.rglob("*")):
        rel_path = p.relative_to(root).as_posix()
        if p.is_dir():
            dirs.append(rel_path)
        elif p.is_file():
            files.append(rel_path)
            size += p.stat().st_size
    preserve: set[str] = set()
    pf = root / PRESERVE_FILE
    if pf.is_file():
        for line in pf.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip().lstrip("/")
            if line and not line.startswith("#"):
                preserve.add(line.lower())
    return Package(version, root, files, dirs, preserve, size, work)


# ---------------------------------------------------------------- резервная копия

def backups_root(base: Path) -> Path:
    return base / "UltraNX"


@dataclass
class UpdateBackup:
    path: Path
    data: dict

    @property
    def created(self) -> datetime:
        try:
            return datetime.fromisoformat(self.data.get("created", ""))
        except ValueError:
            return datetime.fromtimestamp(self.path.stat().st_mtime)

    @property
    def status(self) -> str:
        return self.data.get("status", "")

    @property
    def files_dir(self) -> Path:
        return self.path / "files"


def list_backups(base: Path) -> list[UpdateBackup]:
    root = backups_root(base)
    if not root.is_dir():
        return []
    result = []
    for p in root.iterdir():
        try:
            data = json.loads((p / MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") in ("installed", "failed", "rolled-back", "backed-up"):
            result.append(UpdateBackup(p, data))
    result.sort(key=lambda b: b.created, reverse=True)
    return result


def _save_manifest(path: Path, data: dict) -> None:
    tmp = path / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path / MANIFEST)


def set_status(backup_dir: Path, status: str) -> None:
    try:
        data = json.loads((backup_dir / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    data["status"] = status
    _save_manifest(backup_dir, data)


def _remote(sd_root: str, rel: str) -> str:
    return rnorm(rjoin(sd_root, rel))


def backup_planner(pkg: Package, sd_root: str, base: Path, keep_settings: bool,
                   from_version: str | None):
    """Шаг 1: найти, что архив заменит, и скачать эти файлы с SD на ПК."""

    def plan(client: FtpClient, job: TransferJob) -> tuple[list[str], list[FileOp]]:
        backup_dir = backups_root(base) / backup_stamp()
        files_dir = backup_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        job.result["backup_dir"] = str(backup_dir)

        # Что уже есть на SD: листинг каждой папки архива (поддеревья новых папок пропускаем).
        existing_files: dict[str, int] = {}
        existing_dirs: set[str] = set()
        missing: set[str] = set()
        top_dirs = sorted({d for d in pkg.dirs}, key=lambda d: (d.count("/"), d))
        listed = 0

        def scan(rel_dir: str) -> None:
            nonlocal listed
            listed += 1
            if listed % 25 == 0:
                job.report(f"Проверка файлов на SD: {listed} из {len(top_dirs) + 1} папок")
            try:
                entries = client.list_dir(_remote(sd_root, rel_dir) if rel_dir else sd_root)
            except Exception as exc:  # noqa: BLE001
                if "550" in str(exc):
                    missing.add(rel_dir)
                    return
                raise
            for e in entries:
                rel = f"{rel_dir}/{e.name}" if rel_dir else e.name
                if e.is_dir:
                    existing_dirs.add(rel.lower())
                else:
                    existing_files[rel.lower()] = e.size

        job.report("Проверка файлов на SD…")
        scan("")
        for d in top_dirs:
            job.check_cancel()
            parent = d.rsplit("/", 1)[0] if "/" in d else ""
            if d.lower() not in existing_dirs or parent in missing:
                missing.add(d)
                continue
            scan(d)

        replaced: list[str] = []
        added: list[str] = []
        kept: list[str] = []
        ops: list[FileOp] = []
        dirs: list[str] = []
        for rel in pkg.files:
            if rel.lower() in existing_files:
                if keep_settings and rel.lower() in pkg.preserve:
                    kept.append(rel)
                    continue
                replaced.append(rel)
                local = files_dir.joinpath(*rel.split("/"))
                dirs.append(str(local.parent))
                ops.append(FileOp(_remote(sd_root, rel), str(local), existing_files[rel.lower()]))
            else:
                added.append(rel)
        added_dirs = [d for d in pkg.dirs if d.lower() not in existing_dirs]

        job.result.update(replaced=replaced, added=added, kept=kept, added_dirs=added_dirs,
                          existing_dirs=[_remote(sd_root, d) for d in pkg.dirs
                                         if d.lower() in existing_dirs])
        _save_manifest(backup_dir, {
            "version": 1, "created": datetime.now().isoformat(), "status": "scanning",
            "from_version": from_version, "to_version": pkg.version, "sd_root": sd_root,
            "replaced": replaced, "added_files": added, "added_dirs": added_dirs,
            "kept": kept})
        job.report("")
        return sorted(set(dirs)), ops

    def finish(_client: FtpClient, job: TransferJob) -> None:
        set_status(Path(job.result["backup_dir"]), "backed-up")

    return plan, finish


def install_planner(pkg: Package, sd_root: str, backup_job: TransferJob):
    """Шаг 2: распаковать архив на SD с заменой (кроме сохраняемых настроек)."""
    kept = {k.lower() for k in backup_job.result.get("kept", [])}
    backup_dir = Path(backup_job.result["backup_dir"])

    def plan(_client: FtpClient, job: TransferJob) -> tuple[list[str], list[FileOp]]:
        job.result["backup_dir"] = str(backup_dir)
        job.result["existing_dirs"] = backup_job.result.get("existing_dirs", [])
        set_status(backup_dir, "failed")  # до успешного конца считаем обновление прерванным
        ops = []
        for rel in pkg.files:
            if rel.lower() in kept:
                continue
            local = pkg.root.joinpath(*rel.split("/"))
            ops.append(FileOp(str(local), _remote(sd_root, rel), local.stat().st_size))
        dirs = [_remote(sd_root, d) for d in pkg.dirs]
        return dirs, ops

    def finish(_client: FtpClient, _job: TransferJob) -> None:
        set_status(backup_dir, "installed")

    return plan, finish


def rollback_planner(backup: UpdateBackup, sd_root: str | None = None):
    """Откат: вернуть сохранённые файлы и удалить то, что добавило обновление."""
    data = backup.data
    root = sd_root or data.get("sd_root") or "/"

    def plan(_client: FtpClient, job: TransferJob) -> tuple[list[str], list[FileOp]]:
        ops = []
        dirs = set()
        for rel in data.get("replaced", []):
            local = backup.files_dir.joinpath(*rel.split("/"))
            if not local.is_file():
                raise FtpError(f"В резервной копии нет файла {rel} — откат невозможен.")
            remote = _remote(root, rel)
            dirs.add(remote.rsplit("/", 1)[0] or "/")
            ops.append(FileOp(str(local), remote, local.stat().st_size))
        return sorted(dirs), ops

    def finish(client: FtpClient, job: TransferJob) -> None:
        added = data.get("added_files", [])
        for i, rel in enumerate(added):
            job.check_cancel()
            if i % 20 == 0:
                job.report(f"Удаление добавленных файлов: {i} из {len(added)}")
            try:
                client.delete_file(_remote(root, rel))
            except Exception as exc:  # noqa: BLE001
                if "550" not in str(exc):
                    raise
        for rel in sorted(data.get("added_dirs", []), key=lambda d: d.count("/"), reverse=True):
            try:
                client.rmdir(_remote(root, rel))
            except Exception:  # noqa: BLE001 — в папке могли появиться чужие файлы
                pass
        set_status(backup.path, "rolled-back")

    return plan, finish


def delete_backup(backup: UpdateBackup) -> None:
    shutil.rmtree(backup.path, ignore_errors=True)


def clean_work_dir(pkg: Package | None = None) -> None:
    """Удалить архивы старых версий и распакованные файлы (архив текущей остаётся
    для переустановки — повторно скачивать его не придётся)."""
    if not WORK_DIR.is_dir():
        return
    for p in WORK_DIR.iterdir():
        if pkg is not None and pkg.work is not None and p.resolve() == pkg.work.resolve():
            shutil.rmtree(p / "files", ignore_errors=True)
        else:
            shutil.rmtree(p, ignore_errors=True)


def discard_backup(path: str | None) -> None:
    """Убрать копию, если обновление остановилось до изменения SD."""
    if path:
        shutil.rmtree(path, ignore_errors=True)


def release_notes(rel: Release, limit: int = 4000) -> str:
    """Русская часть описания релиза без разметки Markdown."""
    body = rel.body.replace("\r", "")
    m = re.search(r"#+\s*RU:?\s*\n(.*?)(?:\n#+\s*EN:?|\Z)", body, re.S | re.I)
    text = m.group(1) if m else body
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)      # ссылки → текст
    text = re.sub(r"[*_`]+", "", text)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:limit]
