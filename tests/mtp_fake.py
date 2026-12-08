"""Фальшивое MTP-устройство поверх папки на диске — для проверки MtpClient без Windows.

Ведёт себя как MTP: объекты по идентификаторам (непрозрачным, не путям), запись
целиком потоком, нет докачки, по желанию нет переименования (как у многих
MTP-серверов) и «отключение кабеля» в любой момент.
"""

from __future__ import annotations

import itertools
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable

from fake_switch_server import ON_DISK
from nxdock.core.mtp_client import (MtpDenied, MtpExists, MtpGone, MtpNotFound, MtpObject,
                                    MtpUnsupported)


_DBI_NAMES = {disk: dbi for dbi, disk in ON_DISK.items()}


class FakeMtpDevice:
    root_id = "DEVICE"

    def __init__(self, root: Path, can_rename: bool = True, chunk: int = 64 * 1024):
        self.root = Path(root)
        self.name = "Fake Switch"
        self.can_rename = can_rename
        self.chunk = chunk
        self.gone = False
        self.calls: list[str] = []
        self._ids: dict[str, Path] = {self.root_id: self.root}
        self._by_path: dict[Path, str] = {self.root: self.root_id}
        self._seq = itertools.count(1)
        if not self.root.is_dir():
            raise MtpGone("устройство не отвечает", 0x8007048F)

    # ---- служебное
    def _id(self, path: Path) -> str:
        if path not in self._by_path:
            oid = f"o{next(self._seq)}"
            self._by_path[path] = oid
            self._ids[oid] = path
        return self._by_path[path]

    def _path(self, oid: str) -> Path:
        if self.gone or not self.root.is_dir():  # кабель отключён
            raise MtpGone("устройство отключено", 0x8007048F)
        p = self._ids.get(oid)
        if p is None or not (p.exists() or p.is_symlink()):
            raise MtpNotFound(f"объект {oid} не найден", 0x80070002)
        return p

    def _drop(self, path: Path) -> None:
        for p in [p for p in self._by_path if p == path or path in p.parents]:
            self._ids.pop(self._by_path.pop(p), None)

    # ---- API устройства
    def close(self) -> None:
        self.calls.append("close")

    def children(self, oid: str) -> list[MtpObject]:
        self.calls.append("children")
        folder = self._path(oid)
        if not folder.is_dir():
            raise MtpNotFound("не папка", 0x80070003)
        out = []
        for entry in os.scandir(folder):
            p = Path(entry.path)
            # Не entry.stat(): на Windows это запись каталога NTFS, она обновляется
            # с задержкой и показывает старый размер только что изменённого файла.
            st = p.stat()
            # Хранилища в корне называются как у DBI («1: SD Card»), даже если на диске
            # Windows папка без двоеточия (см. fake_switch_server.ON_DISK).
            name = _DBI_NAMES.get(entry.name, entry.name) if folder == self.root else entry.name
            out.append(MtpObject(self._id(p), name, entry.is_dir(),
                                 0 if entry.is_dir() else st.st_size,
                                 datetime.fromtimestamp(st.st_mtime)))
        return out

    def create_folder(self, parent_id: str, name: str) -> str:
        parent = self._path(parent_id)
        if parent_id == self.root_id:
            raise MtpDenied("нельзя в корне", 0x80070005)
        target = parent / name
        if target.exists():
            raise MtpExists("есть", 0x800700B7)
        target.mkdir()
        return self._id(target)

    def delete(self, oid: str, recursive: bool) -> None:
        p = self._path(oid)
        if p.is_dir():
            if any(p.iterdir()) and not recursive:
                raise MtpDenied("папка не пуста", 0x80070005)
            shutil.rmtree(p)
        else:
            p.unlink()
        self._drop(p)

    def rename(self, oid: str, new_name: str) -> None:
        if not self.can_rename:
            raise MtpUnsupported("переименование не поддерживается", 0x80004001)
        p = self._path(oid)
        target = p.with_name(new_name)
        if target.exists():
            raise MtpExists("есть", 0x800700B7)
        p.rename(target)
        self._drop(p)
        self._id(target)

    def read(self, oid: str, on_chunk: Callable[[bytes], bool]) -> None:
        p = self._path(oid)
        try:
            fh = open(p, "rb")
        except PermissionError as exc:
            raise MtpDenied("нет доступа", 0x80070005) from exc
        with fh:
            while True:
                if self.gone:
                    raise MtpGone("устройство отключено", 0x8007048F)
                data = fh.read(self.chunk)
                if not data or not on_chunk(data):
                    return

    def write(self, parent_id: str, name: str, size: int,
              next_chunk: Callable[[int], bytes | None]) -> bool:
        parent = self._path(parent_id)
        buf = bytearray()
        while True:
            if self.gone:
                raise MtpGone("устройство отключено", 0x8007048F)
            data = next_chunk(self.chunk)
            if data is None:
                return False  # отмена: объект не создаётся
            if not data:
                break
            buf += data
        if len(buf) != size:
            raise MtpDenied(f"размер {len(buf)} ≠ заявленного {size}", 0x80070057)
        # MTP допускает два файла с одним именем; здесь как у настоящего — второй рядом.
        target = parent / name
        if target.exists():
            target = parent / f"{name} (копия {next(self._seq)})"
        target.write_bytes(bytes(buf))
        self._id(target)
        return True
