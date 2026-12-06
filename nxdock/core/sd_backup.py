"""Инкрементальная резервная копия SD-карты.

Каждая копия — полная папка ``<бэкапы>/SD/<дата>/files`` с деревом SD-карты и
манифестом ``snapshot.json``. Файлы, которые не изменились со времени прошлой
копии, не скачиваются заново: на них ставится жёсткая ссылка из прошлой копии
(места на диске они не занимают). Поэтому любую копию можно восстановить или
удалить отдельно, а повторный бэкап идёт в разы быстрее первого.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from functools import cached_property
from datetime import datetime
from pathlib import Path

from .ftp_client import FtpClient, RemoteEntry
from .mods import backup_stamp
from .paths import rjoin
from .transfers import FileOp, TransferJob

MANIFEST = "snapshot.json"
FILES_DIR = "files"
# Если сервер не сообщает дату изменения, маленькие файлы (настройки, ini)
# скачиваются всегда: их размер может не меняться при правке.
SMALL_FILE = 64 * 1024

# Папки корня SD, которые по умолчанию не входят в копию (большие и восстанавливаемые).
HEAVY_DIRS = {
    "nintendo": "Установленные игры и данные консоли — может занимать сотни ГБ",
    "emummc": "Образ эмулируемой NAND — десятки ГБ",
}


@dataclass
class Snapshot:
    path: Path
    created: datetime
    folders: list[str]
    files: dict[str, list]           # rel → [size, mtime iso | None]
    complete: bool = False
    stats: dict = field(default_factory=dict)

    @property
    def files_dir(self) -> Path:
        return self.path / FILES_DIR

    @property
    def total_size(self) -> int:
        return sum(int(v[0]) for v in self.files.values())

    @property
    def title(self) -> str:
        return self.created.strftime("%d.%m.%Y, %H:%M")

    @cached_property
    def ultranx_version(self) -> str | None:
        """Версия Ultra NX на SD в момент копии (из скопированного файла сборки)."""
        from . import ultranx
        path = self.files_dir.joinpath(*ultranx.VERSION_FILE.split("/"))
        try:
            return ultranx.version_from_packs(path.read_text("utf-8", "replace"))
        except OSError:
            return None


def backups_root(base: Path) -> Path:
    return base / "SD"


def load_snapshot(path: Path) -> Snapshot | None:
    try:
        raw = json.loads((path / MANIFEST).read_text(encoding="utf-8"))
        created = datetime.fromisoformat(raw["created"])
    except (OSError, ValueError, KeyError):
        return None
    return Snapshot(path, created, list(raw.get("folders", [])), dict(raw.get("files", {})),
                    bool(raw.get("complete")), dict(raw.get("stats", {})))


def list_snapshots(base: Path) -> list[Snapshot]:
    """Готовые копии, новые первыми. Незавершённые (прерванные) не показываются."""
    root = backups_root(base)
    if not root.is_dir():
        return []
    result = []
    for p in root.iterdir():
        if p.is_dir():
            snap = load_snapshot(p)
            if snap is not None and snap.complete:
                result.append(snap)
    result.sort(key=lambda s: s.created, reverse=True)
    return result


def _write_manifest(snap_dir: Path, data: dict) -> None:
    tmp = snap_dir / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(snap_dir / MANIFEST)


def _mtime_key(e: RemoteEntry) -> str | None:
    if e.mtime is None or e.mtime.year < 1990:
        return None
    return e.mtime.isoformat(timespec="minutes")


def _unchanged(prev: list | None, size: int, mtime: str | None) -> bool:
    if prev is None or int(prev[0]) != size:
        return False
    prev_mtime = prev[1] if len(prev) > 1 else None
    if mtime and prev_mtime:
        return mtime == prev_mtime
    return size >= SMALL_FILE


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def make_planner(base: Path, sd_root: str, folders: list[str]):
    """План бэкапа для TransferManager.custom: скачать новое, связать неизменное."""

    def plan(client: FtpClient, job: TransferJob) -> tuple[list[str], list[FileOp]]:
        previous = next(iter(list_snapshots(base)), None)
        snap_dir = backups_root(base) / backup_stamp()
        files_dir = snap_dir / FILES_DIR
        files_dir.mkdir(parents=True, exist_ok=True)
        job.result["snapshot"] = str(snap_dir)

        manifest: dict[str, list] = {}
        dirs: list[str] = [str(files_dir)]
        ops: list[FileOp] = []
        linked = linked_bytes = 0
        scanned = 0
        job.report("Сканирование SD-карты…")
        root_entries = {e.name: e for e in client.list_dir(sd_root)}
        for folder in folders:
            remote = rjoin(sd_root, folder)
            job.report(f"Сканирование: {folder}")
            top = root_entries.get(folder)  # папка или одиночный файл в корне SD
            if top is None:
                continue
            items = [top] if not top.is_dir else list(client.walk_files(remote))
            if top.is_dir:
                dirs.append(str(files_dir / folder))
            for e in items:
                job.check_cancel()
                rel = e.path[len(sd_root.rstrip("/")) + 1:] if sd_root != "/" else e.path[1:]
                local = files_dir.joinpath(*rel.split("/"))
                if e.is_dir:
                    dirs.append(str(local))
                    continue
                scanned += 1
                if scanned % 200 == 0:
                    job.report(f"Сканирование: {rel.rsplit('/', 1)[0]} · {scanned} файлов")
                mtime = _mtime_key(e)
                manifest[rel] = [e.size, mtime]
                prev = previous.files.get(rel) if previous else None
                old = previous.files_dir.joinpath(*rel.split("/")) if previous else None
                if old is not None and _unchanged(prev, e.size, mtime) and old.is_file() \
                        and old.stat().st_size == e.size:
                    local.parent.mkdir(parents=True, exist_ok=True)
                    _link_or_copy(old, local)
                    linked += 1
                    linked_bytes += e.size
                else:
                    ops.append(FileOp(e.path, str(local), e.size))

        job.result.update(manifest=manifest, linked=linked, linked_bytes=linked_bytes,
                          downloaded=len(ops), downloaded_bytes=sum(o.size for o in ops))
        _write_manifest(snap_dir, {"version": 1, "created": datetime.now().isoformat(),
                                   "folders": folders, "files": manifest, "complete": False})
        job.report("")
        return dirs, ops

    def finish(_client: FtpClient, job: TransferJob) -> None:
        r = job.result
        # Файлы, которые консоль не отдала (ключи Atmosphère), в копию не попали.
        root = sd_root.rstrip("/")
        for src in job.skipped:
            r["manifest"].pop(src[len(root) + 1:] if root else src.lstrip("/"), None)
        r["skipped"] = list(job.skipped)
        _write_manifest(Path(r["snapshot"]), {
            "version": 1, "created": datetime.now().isoformat(), "folders": folders,
            "files": r["manifest"], "complete": True,
            "stats": {k: r[k] for k in ("linked", "linked_bytes", "downloaded",
                                         "downloaded_bytes")}})

    return plan, finish


def discard_incomplete(job: TransferJob) -> None:
    """Убрать копию, прерванную на середине."""
    path = job.result.get("snapshot")
    if path:
        shutil.rmtree(path, ignore_errors=True)


def delete_snapshot(snap: Snapshot) -> None:
    # Жёсткие ссылки: удаление одной копии не затрагивает файлы других.
    shutil.rmtree(snap.path, ignore_errors=True)


