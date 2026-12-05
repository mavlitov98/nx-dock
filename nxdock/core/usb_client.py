"""Подключение к консоли по USB-кабелю (DBI → «Запустить\u00a0MTP-\u2060соединение»).

Ubuntu сама работает с MTP-устройствами через GVfs (gvfsd-mtp): консоль доступна
как mtp://…/, а внутри — те же папки, что и по FTP («1: SD Card», «Installed games»,
папки установки). UsbClient повторяет интерфейс FtpClient, поэтому разделы
программы работают одинаково для Wi-Fi и кабеля.

Ошибки приводятся к тем же типам, что у FTP: «нет файла / нельзя» — ftplib.error_perm
с кодом 550 (на это рассчитан остальной код), пропажа устройства — ConnectionLost.
"""

from __future__ import annotations

import ftplib
import os
import tempfile
import threading
from datetime import datetime
from typing import Callable

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .ftp_client import (BLOCK_SIZE, Cancelled, ConnectionConfig, ConnectionLost,  # noqa: E402
                         FtpClient, FtpError, ProgressCb, RemoteEntry)
from .paths import rjoin, rname, rnorm, rparent  # noqa: E402

USB_HOST = "usb"  # так подключение по кабелю подписано в настройках и статусе
ATTRS = "standard::name,standard::type,standard::size,time::modified"
MOUNT_TIMEOUT = 30

_IO = Gio.IOErrorEnum
# «Нет такого файла / нельзя / не поддерживается» — как отказ FTP-сервера (550).
_PERM_CODES = {_IO.NOT_FOUND, _IO.EXISTS, _IO.PERMISSION_DENIED, _IO.NOT_EMPTY,
               _IO.IS_DIRECTORY, _IO.NOT_DIRECTORY, _IO.INVALID_FILENAME, _IO.NOT_SUPPORTED,
               _IO.READ_ONLY, _IO.FILENAME_TOO_LONG, _IO.INVALID_ARGUMENT, _IO.NOT_REGULAR_FILE}


def _map_error(exc: GLib.Error) -> BaseException:
    if exc.domain != "g-io-error-quark":
        return ConnectionLost(f"Ошибка USB-подключения: {exc.message}")
    code = _IO(exc.code)
    if code == _IO.CANCELLED:
        return Cancelled()
    if code == _IO.NO_SPACE:
        return ftplib.error_perm("552 Недостаточно места на консоли")
    if code in _PERM_CODES:
        prefix = "502" if code == _IO.NOT_SUPPORTED else "550"
        return ftplib.error_perm(f"{prefix} {exc.message}")
    # NOT_MOUNTED, CLOSED, TIMED_OUT, FAILED («устройство отключено», ошибки libmtp)…
    return ConnectionLost("Связь с консолью по USB потеряна. Проверьте кабель и что в DBI "
                          f"выбрано «Запустить\u00a0MTP-\u2060соединение». ({exc.message})")


# ---------------------------------------------------------------- поиск устройства

SWITCH_HINTS = ("switch", "nintendo", "dbi")


def find_devices() -> list[tuple[str, str, Gio.Volume | None]]:
    """MTP-устройства: (название, URI корня или '', том для подключения).

    Вызывать из главного потока (GVolumeMonitor живёт в главном контексте).
    Консоль Switch — первой в списке.
    """
    mon = Gio.VolumeMonitor.get()
    found: list[tuple[str, str, Gio.Volume | None]] = []
    seen: set[str] = set()
    for m in mon.get_mounts():
        root = m.get_root()
        if root is not None and root.get_uri_scheme() == "mtp":
            uri = root.get_uri()
            seen.add(uri)
            found.append((m.get_name(), uri, None))
    for v in mon.get_volumes():
        if v.get_mount() is not None:
            continue
        ar = v.get_activation_root()
        uri = ar.get_uri() if ar is not None else ""
        is_mtp = (ar is not None and ar.get_uri_scheme() == "mtp") or \
            "mtp" in (v.get_identifier("class") or "").lower()
        if not is_mtp and ar is None:
            # gvfs-mtp-volume-monitor не всегда отдаёт activation root — узнаём по значку
            icon = v.get_icon()
            names = icon.get_names() if isinstance(icon, Gio.ThemedIcon) else []
            is_mtp = any("phone" in n or "multimedia-player" in n for n in names) and \
                any(h in v.get_name().lower() for h in SWITCH_HINTS)
        if is_mtp and uri not in seen:
            found.append((v.get_name(), uri, v))
    found.sort(key=lambda d: not any(h in d[0].lower() for h in SWITCH_HINTS))
    return found


def mount_volume(volume: Gio.Volume, on_done: Callable[[str | None, str], None]) -> None:
    """Подключить том MTP (асинхронно, главный поток): on_done(uri корня или None, ошибка)."""
    def finished(vol: Gio.Volume, res: Gio.AsyncResult) -> None:
        try:
            vol.mount_finish(res)
        except GLib.Error as exc:
            if not exc.matches(Gio.io_error_quark(), _IO.ALREADY_MOUNTED):
                on_done(None, exc.message)
                return
        mount = vol.get_mount()
        on_done(mount.get_root().get_uri() if mount else None,
                "" if mount else "Не удалось открыть консоль по USB")

    volume.mount(Gio.MountMountFlags.NONE, None, None, finished)


# ---------------------------------------------------------------- клиент

class UsbClient:
    """Работа с консолью через GVfs. Тот же интерфейс, что у FtpClient (config.host — URI)."""

    def __init__(self, config: ConnectionConfig, retries: int = 0):
        self.config = config
        self._lock = threading.RLock()
        self._root: Gio.File | None = None
        self.welcome = ""

    # ---- соединение
    @property
    def connected(self) -> bool:
        return self._root is not None

    def connect(self) -> None:
        with self._lock:
            uri = (self.config.host or "").strip()
            if not uri or uri == USB_HOST:
                raise ConnectionLost("Консоль по USB не найдена. Подключите кабель и выберите "
                                     "в DBI «Запустить\u00a0MTP-\u2060соединение».")
            root = Gio.File.new_for_uri(uri)
            try:
                info = root.query_info("standard::display-name",
                                       Gio.FileQueryInfoFlags.NONE, None)
            except GLib.Error as exc:
                if exc.matches(Gio.io_error_quark(), _IO.NOT_MOUNTED):
                    self._mount(root)
                    info = root.query_info("standard::display-name",
                                           Gio.FileQueryInfoFlags.NONE, None)
                else:
                    raise _map_error(exc) from exc
            self._root = root
            self.welcome = f"USB (MTP): {info.get_display_name()}"

    @staticmethod
    def _mount(root: Gio.File) -> None:
        """Подключить том из фонового потока (свой главный контекст на время операции)."""
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        result: dict = {}
        try:
            def finished(f: Gio.File, res: Gio.AsyncResult) -> None:
                try:
                    f.mount_enclosing_volume_finish(res)
                except GLib.Error as exc:
                    if not exc.matches(Gio.io_error_quark(), _IO.ALREADY_MOUNTED):
                        result["error"] = exc
                result["done"] = True

            root.mount_enclosing_volume(Gio.MountMountFlags.NONE, None, None, finished)
            deadline = GLib.get_monotonic_time() + MOUNT_TIMEOUT * 1_000_000
            while "done" not in result and GLib.get_monotonic_time() < deadline:
                ctx.iteration(True)
        finally:
            ctx.pop_thread_default()
        if "error" in result:
            raise _map_error(result["error"])
        if "done" not in result:
            raise ConnectionLost("Консоль не ответила по USB")

    def close(self) -> None:
        with self._lock:
            self._root = None  # том не отключаем: им могут пользоваться «Файлы»

    def reset(self) -> None:
        self.close()

    def _ensure(self) -> Gio.File:
        if self._root is None:
            self.connect()
        assert self._root is not None
        return self._root

    def _file(self, path: str) -> Gio.File:
        f = self._ensure()
        for part in rnorm(path).split("/"):
            if part:
                f = f.get_child(part)
        return f

    def _call(self, fn: Callable[[], object], on_root: bool = False):
        with self._lock:
            try:
                return fn()
            except GLib.Error as exc:
                err = _map_error(exc)
                # Корень устройства пропал — это отключённый кабель, а не «нет файла».
                if on_root and not isinstance(err, Cancelled):
                    err = ConnectionLost("Консоль отключена от USB. Проверьте кабель и что в DBI "
                                         "выбрано «Запустить\u00a0MTP-\u2060соединение».")
                if isinstance(err, ConnectionLost):
                    self._root = None
                raise err from exc

    # ---- служебное
    def noop(self) -> None:
        self._call(lambda: self._ensure().query_info("standard::type",
                                                     Gio.FileQueryInfoFlags.NONE, None),
                   on_root=True)

    def pwd(self) -> str:
        return "/"

    # ---- листинг
    def list_dir(self, path: str) -> list[RemoteEntry]:
        path = rnorm(path)

        def op() -> list[RemoteEntry]:
            result = []
            en = self._file(path).enumerate_children(
                ATTRS, Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS, None)
            try:
                while (info := en.next_file(None)) is not None:
                    name = info.get_name()
                    is_dir = info.get_file_type() == Gio.FileType.DIRECTORY
                    dt = info.get_modification_date_time()
                    mtime = datetime.fromtimestamp(dt.to_unix()) if dt is not None else None
                    result.append(RemoteEntry(name=name, path=rjoin(path, name), is_dir=is_dir,
                                              size=0 if is_dir else info.get_size(), mtime=mtime))
            finally:
                en.close(None)
            return result

        entries = self._call(op, on_root=path == "/")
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
        self._call(lambda: self._file(path).make_directory(None))

    def makedirs(self, path: str, known: set[str] | None = None) -> None:
        path = rnorm(path)
        current = "/"
        for part in [p for p in path.split("/") if p]:
            current = rjoin(current, part)
            if known is not None and current in known:
                continue
            try:
                self.mkdir(current)
            except ftplib.error_perm:
                pass  # уже есть (или это корень хранилища)
            if known is not None:
                known.add(current)

    def delete_file(self, path: str) -> None:
        self._call(lambda: self._file(path).delete(None))

    def rmdir(self, path: str) -> None:
        self._call(lambda: self._file(path).delete(None))

    def rename(self, src: str, dst: str) -> None:
        src, dst = rnorm(src), rnorm(dst)
        if rparent(src) == rparent(dst):
            self._call(lambda: self._file(src).set_display_name(rname(dst), None))
            return
        try:
            self._call(lambda: self._file(src).move(self._file(dst), Gio.FileCopyFlags.NONE,
                                                    None, None, None))
        except ftplib.error_perm as exc:
            if not str(exc).startswith("502"):
                raise
            self._move_via_pc(src, dst)  # MTP-сервер не умеет переносить между папками

    def _move_via_pc(self, src: str, dst: str) -> None:
        """Перенос копированием через временную папку на ПК, затем удаление исходного."""
        if self.exists(dst):
            raise ftplib.error_perm(f"550 {rname(dst)} уже существует")
        with tempfile.TemporaryDirectory(prefix="nxdock-mtp-") as tmp:
            if self.is_dir(src):
                entries = list(self.walk_files(src))
                self.makedirs(dst)
                for e in entries:
                    rel = e.path[len(src):].lstrip("/")
                    if e.is_dir:
                        self.makedirs(rjoin(dst, rel))
                    else:
                        local = os.path.join(tmp, "f")
                        self.download_file(e.path, local)
                        self.upload_file(local, rjoin(dst, rel))
                self.delete_recursive(src)
            else:
                local = os.path.join(tmp, "f")
                self.download_file(src, local)
                self.upload_file(local, dst)
                self.delete_file(src)

    # ---- передача файлов
    @staticmethod
    def _progress(progress: ProgressCb | None, cancel: threading.Event | None,
                  cancellable: Gio.Cancellable):
        last = [0]

        def cb(current: int, _total: int, *_data) -> None:
            if cancel is not None and cancel.is_set():
                cancellable.cancel()
                return
            if progress and current > last[0]:
                progress(current - last[0])
                last[0] = current
        return cb

    def _copy(self, src: Gio.File, dst: Gio.File, progress: ProgressCb | None,
              cancel: threading.Event | None) -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        cancellable = Gio.Cancellable()
        cb = self._progress(progress, cancel, cancellable)
        src.copy(dst, Gio.FileCopyFlags.OVERWRITE, cancellable, cb, None)

    def upload_file(self, local_path: str, remote_path: str, progress: ProgressCb | None = None,
                    cancel: threading.Event | None = None) -> None:
        remote_path = rnorm(remote_path)

        def op() -> None:
            src, dst = Gio.File.new_for_path(local_path), self._file(remote_path)
            try:
                self._copy(src, dst, progress, cancel)
            except GLib.Error as exc:
                # MTP часто не умеет перезаписывать: удаляем старый файл и пробуем снова.
                if exc.matches(Gio.io_error_quark(), _IO.EXISTS) or \
                        exc.matches(Gio.io_error_quark(), _IO.NOT_SUPPORTED):
                    dst.delete(None)
                    self._copy(src, dst, progress, cancel)
                else:
                    raise

        self._call(op)

    def download_file(self, remote_path: str, local_path: str, progress: ProgressCb | None = None,
                      cancel: threading.Event | None = None, resume: bool = False) -> None:
        remote_path = rnorm(remote_path)
        # MTP не умеет докачку: начинаем файл заново.
        if resume and os.path.exists(local_path):
            if progress:
                progress(-os.path.getsize(local_path))
            os.remove(local_path)
        self._call(lambda: self._copy(self._file(remote_path), Gio.File.new_for_path(local_path),
                                      progress, cancel))

    # ---- небольшие файлы целиком и фрагменты
    def read_range(self, remote_path: str, offset: int, length: int, whole: bool = False) -> bytes:
        remote_path = rnorm(remote_path)

        def op() -> bytes:
            stream = self._file(remote_path).read(None)
            try:
                if offset:
                    if stream.can_seek():
                        stream.seek(offset, GLib.SeekType.SET, None)
                    else:
                        left = offset
                        while left > 0:
                            skipped = stream.skip(min(left, BLOCK_SIZE), None)
                            if skipped <= 0:
                                return b""
                            left -= skipped
                buf = bytearray()
                complete = False
                while len(buf) < length:
                    chunk = stream.read_bytes(min(BLOCK_SIZE, length - len(buf)), None).get_data()
                    if not chunk:
                        complete = True
                        break
                    buf += chunk
                if whole and not complete and len(buf) >= length:
                    # проверим, правда ли файл длиннее лимита
                    if stream.read_bytes(1, None).get_size():
                        raise FtpError("Файл слишком большой")
                return bytes(buf)
            finally:
                stream.close(None)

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


def detect_install_root(client) -> str:
    """Папка установки игр у DBI по USB: «… SD Card install» (или любая «… install»)."""
    try:
        entries = client.list_dir("/")
    except Exception:  # noqa: BLE001
        return ""
    candidates = [e for e in entries if e.is_dir and "install" in e.name.lower()
                  and "installed" not in e.name.lower()]
    candidates.sort(key=lambda e: ("sd" not in e.name.lower(), e.name.lower()))
    return candidates[0].path if candidates else ""
