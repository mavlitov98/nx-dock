"""Клиент MTP поверх «объектного» устройства (на Windows — WPD, см. wpd.py).

MTP не знает путей: у каждого файла и папки есть идентификатор объекта, а дерево
обходится перечислением детей. MtpClient переводит пути вида «/1: SD Card/switch»
в идентификаторы (с кэшем папок) и повторяет интерфейс FtpClient, поэтому разделы
программы работают одинаково по Wi-Fi и по кабелю.

Устройство (backend) — объект с методами:
    children(obj_id) -> list[MtpObject]
    create_folder(parent_id, name) -> obj_id
    delete(obj_id, recursive)
    rename(obj_id, new_name)                  # может бросить MtpUnsupported
    read(obj_id, on_chunk)                    # on_chunk(bytes) -> False = прервать
    write(parent_id, name, size, next_chunk)  # next_chunk(n) -> bytes; None = отмена
    close()
и атрибутами root_id, name. Ошибки — исключения Mtp* ниже.
"""

from __future__ import annotations

import ftplib
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .ftp_client import (Cancelled, ConnectionConfig, ConnectionLost, FtpClient,
                         FtpError, ProgressCb, RemoteEntry)
from .paths import rjoin, rname, rnorm, rparent

log = logging.getLogger(__name__)

LOST_HINT = ("Проверьте кабель и что в DBI выбрано «Запустить MTP-⁠соединение».")


# ---------------------------------------------------------------- ошибки устройства

class MtpError(Exception):
    """Ошибка устройства; code — исходный код (HRESULT на Windows), для журнала."""

    def __init__(self, message: str = "", code: int = 0):
        super().__init__(message)
        self.code = code


class MtpNotFound(MtpError):
    pass


class MtpExists(MtpError):
    pass


class MtpDenied(MtpError):
    pass


class MtpUnsupported(MtpError):
    pass


class MtpNoSpace(MtpError):
    pass


class MtpGone(MtpError):
    """Устройство отключено или перестало отвечать."""


@dataclass
class MtpObject:
    id: str
    name: str
    is_dir: bool
    size: int = 0
    mtime: datetime | None = None


def _to_ftp_error(exc: MtpError) -> BaseException:
    """Ошибки устройства → те же типы, что у FTP (на них рассчитан остальной код)."""
    text = str(exc) or type(exc).__name__
    if isinstance(exc, MtpNoSpace):
        return ftplib.error_perm("552 Недостаточно места на консоли")
    if isinstance(exc, MtpUnsupported):
        return ftplib.error_perm(f"502 {text}")
    if isinstance(exc, (MtpNotFound, MtpExists, MtpDenied)):
        return ftplib.error_perm(f"550 {text}")
    return ConnectionLost(f"Связь с консолью по USB потеряна. {LOST_HINT} ({text})")


# ---------------------------------------------------------------- клиент

class MtpClient:
    """Тот же интерфейс, что у FtpClient; config.host — идентификатор устройства."""

    def __init__(self, config: ConnectionConfig, opener: Callable[[str], object]):
        self.config = config
        self._open_device = opener
        self._lock = threading.RLock()
        self._dev = None
        # Кэш дерева: путь папки → {имя: объект}. Пути — как в FtpClient (POSIX).
        self._dirs: dict[str, dict[str, MtpObject]] = {}
        self.welcome = ""

    # ---- соединение
    @property
    def connected(self) -> bool:
        return self._dev is not None

    def connect(self) -> None:
        with self._lock:
            device_id = (self.config.host or "").strip()
            if not device_id or device_id == "usb":
                raise ConnectionLost(f"Консоль по USB не найдена. Подключите кабель. {LOST_HINT}")
            try:
                dev = self._open_device(device_id)
            except MtpError as exc:
                raise ConnectionLost(f"Не удалось открыть консоль по USB. {LOST_HINT} ({exc})") \
                    from exc
            self._dev = dev
            self._dirs.clear()
            self.welcome = f"USB (MTP): {getattr(dev, 'name', '') or 'устройство'}"

    def close(self) -> None:
        with self._lock:
            dev, self._dev = self._dev, None
            self._dirs.clear()
            if dev is not None:
                try:
                    dev.close()
                except Exception:  # noqa: BLE001 - устройство уже могли отключить
                    pass

    def reset(self) -> None:
        self.close()

    def _device(self):
        if self._dev is None:
            self.connect()
        return self._dev

    def _call(self, fn: Callable[[], object]):
        """Выполнить операцию; ошибки устройства → ошибки FTP, обрыв → сброс соединения."""
        with self._lock:
            try:
                return fn()
            except MtpError as exc:
                level = logging.INFO if isinstance(exc, (MtpNotFound, MtpExists, MtpUnsupported)) \
                    else logging.WARNING
                log.log(level, "MTP: %s (код 0x%08X)", exc or type(exc).__name__,
                        exc.code & 0xFFFFFFFF)
                err = _to_ftp_error(exc)
                if isinstance(err, ConnectionLost):
                    self.close()
                raise err from exc

    # ---- пути → объекты
    def _children(self, path: str, fresh: bool = False) -> dict[str, MtpObject]:
        path = rnorm(path)
        if not fresh and path in self._dirs:
            return self._dirs[path]
        obj_id = self._device().root_id if path == "/" else self._resolve(path, want_dir=True).id
        listing = {o.name: o for o in self._device().children(obj_id)}
        self._dirs[path] = listing
        return listing

    def _resolve(self, path: str, want_dir: bool | None = None) -> MtpObject:
        path = rnorm(path)
        if path == "/":
            return MtpObject(self._device().root_id, "/", True)
        parent, name = rparent(path), rname(path)
        obj = self._children(parent).get(name)
        if obj is None and parent in self._dirs:
            obj = self._children(parent, fresh=True).get(name)  # кэш мог устареть
        if obj is None:
            raise MtpNotFound(f"{name}: нет такого файла или папки")
        if want_dir is True and not obj.is_dir:
            raise MtpNotFound(f"{name}: это не папка")
        return obj

    def _forget(self, path: str) -> None:
        """Сбросить кэш папки, всего, что внутри, и списка её родителя."""
        path = rnorm(path)
        prefix = path.rstrip("/") + "/"
        for p in [p for p in self._dirs if p == path or p.startswith(prefix)]:
            del self._dirs[p]
        self._dirs.pop(rparent(path), None)

    def _with_retry(self, fn: Callable[[], object]):
        """Повторить операцию один раз с чистым кэшем: объект могли изменить на консоли."""
        try:
            return fn()
        except MtpNotFound:
            self._dirs.clear()
            return fn()

    # ---- служебное
    def noop(self) -> None:
        self._call(lambda: self._children("/", fresh=True))

    def pwd(self) -> str:
        return "/"

    # ---- листинг
    def list_dir(self, path: str) -> list[RemoteEntry]:
        path = rnorm(path)

        def op() -> list[RemoteEntry]:
            listing = self._with_retry(lambda: self._children(path, fresh=True))
            return [RemoteEntry(name=o.name, path=rjoin(path, o.name), is_dir=o.is_dir,
                                size=0 if o.is_dir else o.size, mtime=o.mtime)
                    for o in listing.values()]

        entries = self._call(op)
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries  # type: ignore[return-value]

    # Общая логика поверх list_dir/delete_file — та же, что у FTP.
    exists = FtpClient.exists
    is_dir = FtpClient.is_dir
    walk_files = FtpClient.walk_files
    delete_recursive = FtpClient.delete_recursive
    delete = FtpClient.delete
    read_bytes = FtpClient.read_bytes

    # ---- изменение
    def mkdir(self, path: str) -> None:
        path = rnorm(path)

        def op() -> None:
            parent, name = rparent(path), rname(path)
            if parent == "/":
                raise MtpDenied("В корне устройства нельзя создавать папки")
            if name in self._children(parent, fresh=True):
                raise MtpExists(f"{name} уже существует")
            new_id = self._device().create_folder(self._resolve(parent, want_dir=True).id, name)
            self._children(parent)[name] = MtpObject(str(new_id), name, True)
            self._dirs[path] = {}

        self._call(op)

    def makedirs(self, path: str, known: set[str] | None = None) -> None:
        path = rnorm(path)
        current = "/"
        for part in [p for p in path.split("/") if p]:
            current = rjoin(current, part)
            if rparent(current) == "/" or (known is not None and current in known):
                continue  # хранилище в корне создать нельзя — оно уже есть
            try:
                self.mkdir(current)
            except ftplib.error_perm:
                pass  # уже есть (или это хранилище в корне)
            if known is not None:
                known.add(current)

    def _remove(self, path: str, recursive: bool) -> None:
        path = rnorm(path)

        def op() -> None:
            obj = self._with_retry(lambda: self._resolve(path))
            self._device().delete(obj.id, recursive)
            self._forget(path)

        self._call(op)

    def delete_file(self, path: str) -> None:
        self._remove(path, recursive=False)

    def rmdir(self, path: str) -> None:
        self._remove(path, recursive=False)

    def rename(self, src: str, dst: str) -> None:
        src, dst = rnorm(src), rnorm(dst)
        if rparent(src) == rparent(dst):
            def op() -> None:
                if rname(dst) in self._children(rparent(dst), fresh=True):
                    raise MtpExists(f"{rname(dst)} уже существует")
                obj = self._resolve(src)
                self._device().rename(obj.id, rname(dst))
                self._forget(src)

            try:
                self._call(op)
                return
            except ftplib.error_perm as exc:
                if not str(exc).startswith("502"):
                    raise
        self._move_via_pc(src, dst)  # MTP-сервер не умеет переименовывать или переносить

    def _move_via_pc(self, src: str, dst: str) -> None:
        """Перенос копированием через временную папку на ПК, затем удаление исходного."""
        if self.exists(dst):
            raise ftplib.error_perm(f"550 {rname(dst)} уже существует")
        with tempfile.TemporaryDirectory(prefix="nxdock-mtp-") as tmp:
            local = os.path.join(tmp, "f")
            if self.is_dir(src):
                entries = list(self.walk_files(src))
                self.makedirs(dst)
                for e in entries:
                    rel = e.path[len(src):].lstrip("/")
                    if e.is_dir:
                        self.makedirs(rjoin(dst, rel))
                    else:
                        self.download_file(e.path, local)
                        self.upload_file(local, rjoin(dst, rel))
                self.delete_recursive(src)
            else:
                self.download_file(src, local)
                self.upload_file(local, dst)
                self.delete_file(src)

    # ---- передача файлов
    def upload_file(self, local_path: str, remote_path: str, progress: ProgressCb | None = None,
                    cancel: threading.Event | None = None) -> None:
        remote_path = rnorm(remote_path)
        parent, name = rparent(remote_path), rname(remote_path)
        size = os.path.getsize(local_path)

        def op() -> None:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            folder = self._with_retry(lambda: self._resolve(parent, want_dir=True))
            # MTP допускает два файла с одним именем — старый удаляем заранее.
            old = self._children(parent, fresh=True).get(name)
            if old is not None:
                if old.is_dir:
                    raise MtpExists(f"{name}: уже есть папка с таким именем")
                self._device().delete(old.id, False)
            self._dirs.pop(parent, None)
            with open(local_path, "rb") as fh:
                def next_chunk(n: int) -> bytes | None:
                    if cancel is not None and cancel.is_set():
                        return None
                    data = fh.read(n)
                    if data and progress:
                        progress(len(data))
                    return data

                done = self._device().write(folder.id, name, size, next_chunk)
            self._dirs.pop(parent, None)
            if not done:
                raise Cancelled()

        self._call(op)

    def download_file(self, remote_path: str, local_path: str, progress: ProgressCb | None = None,
                      cancel: threading.Event | None = None, resume: bool = False) -> None:
        remote_path = rnorm(remote_path)
        # MTP не умеет докачку: начинаем файл заново.
        if resume and os.path.exists(local_path):
            if progress:
                progress(-os.path.getsize(local_path))
            os.remove(local_path)

        def op() -> None:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            obj = self._with_retry(lambda: self._resolve(remote_path))
            if obj.is_dir:
                raise MtpNotFound(f"{obj.name}: это папка")
            stopped = [False]
            with open(local_path, "wb") as fh:
                def on_chunk(data: bytes) -> bool:
                    if cancel is not None and cancel.is_set():
                        stopped[0] = True
                        return False
                    fh.write(data)
                    if progress:
                        progress(len(data))
                    return True

                self._device().read(obj.id, on_chunk)
            if stopped[0]:
                raise Cancelled()

        self._call(op)

    # ---- небольшие файлы целиком и фрагменты
    def read_range(self, remote_path: str, offset: int, length: int, whole: bool = False) -> bytes:
        remote_path = rnorm(remote_path)
        buf = bytearray()
        state = {"skip": offset, "more": False}

        def on_chunk(data: bytes) -> bool:
            if state["skip"]:
                cut = min(state["skip"], len(data))
                data = data[cut:]
                state["skip"] -= cut
                if not data:
                    return True
            room = length - len(buf)
            buf.extend(data[:room])
            if len(data) > room:
                state["more"] = True
                return False
            return True

        def op() -> bytes:
            obj = self._with_retry(lambda: self._resolve(remote_path))
            self._device().read(obj.id, on_chunk)
            if whole and state["more"]:
                raise FtpError("Файл слишком большой")
            return bytes(buf)

        return self._call(op)  # type: ignore[return-value]

    def write_bytes(self, remote_path: str, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(prefix="nxdock-mtp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            self.upload_file(tmp, remote_path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

