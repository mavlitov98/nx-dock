"""Потокобезопасный FTP-клиент с автоматическим переподключением.

Модуль не зависит от GTK: его можно использовать из любых потоков и тестов.
Все операции блокирующие — UI вызывает их через фоновые задачи (core.tasks).
"""

from __future__ import annotations

import ftplib
import os
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Iterator

from .paths import rjoin, rname, rnorm, rparent

BLOCK_SIZE = 256 * 1024
CONNECT_TIMEOUT = 10
IO_TIMEOUT = 30


# ---------------------------------------------------------------- ошибки

class FtpError(Exception):
    """Понятная пользователю ошибка FTP."""


class ConnectionLost(FtpError):
    """Соединение с консолью потеряно."""


class Cancelled(Exception):
    """Операция отменена пользователем."""


NETWORK_ERRORS = (OSError, EOFError, socket.timeout, ftplib.error_temp, ftplib.error_proto)


def friendly_error(exc: BaseException) -> str:
    if isinstance(exc, FtpError):
        return str(exc)
    if isinstance(exc, ConnectionRefusedError):
        return "Консоль отклонила подключение. Убедитесь, что в DBI запущен FTP-сервер."
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "Консоль не отвечает (истекло время ожидания). Проверьте IP-адрес и Wi-Fi."
    if isinstance(exc, socket.gaierror):
        return "Неверный адрес консоли."
    if isinstance(exc, OSError) and exc.errno in (113, 101):
        return "Консоль недоступна в сети. Проверьте, что ПК и Switch в одной сети."
    if isinstance(exc, ftplib.error_perm):
        text = str(exc)
        if text.startswith("530"):
            return "Неверный логин или пароль."
        if text.startswith("550"):
            return "Файл или папка недоступны (550). Возможно, путь не существует или защищён."
        return f"Сервер отклонил команду: {text}"
    if isinstance(exc, (EOFError, ConnectionResetError, BrokenPipeError)):
        return "Соединение с консолью разорвано."
    return str(exc) or exc.__class__.__name__


# ---------------------------------------------------------------- модели

@dataclass
class ConnectionConfig:
    host: str
    port: int = 5000
    username: str = ""
    password: str = ""
    passive: bool = True


@dataclass
class RemoteEntry:
    name: str
    path: str
    is_dir: bool
    size: int = 0
    mtime: datetime | None = None
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- парсинг LIST

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

_UNIX_RE = re.compile(
    r"^(?P<perm>[\-dlbcps][^\s]*)\s+.*?(?P<size>\d+)\s+"
    r"(?P<mon>[A-Za-z]{3})\s+(?P<day>\d{1,2})\s+(?P<ty>\d{1,2}:\d{2}|\d{4})\s(?P<name>.+)$"
)
_DOS_RE = re.compile(
    r"^(?P<date>\d{2}-\d{2}-\d{2,4})\s+(?P<time>\d{1,2}:\d{2}(?:AM|PM)?)\s+"
    r"(?P<sz><DIR>|\d+)\s+(?P<name>.+)$", re.IGNORECASE
)


def parse_list_line(line: str, base: str) -> RemoteEntry | None:
    line = line.rstrip("\r\n")
    if not line or line.lower().startswith("total"):
        return None
    m = _UNIX_RE.match(line)
    if m:
        name = m.group("name")
        kind = m.group("perm")[0]
        if kind == "l" and " -> " in name:
            name = name.split(" -> ", 1)[0]
        mtime = None
        mon = _MONTHS.get(m.group("mon").lower())
        if mon:
            try:
                ty = m.group("ty")
                day = int(m.group("day"))
                if ":" in ty:
                    hh, mm = (int(x) for x in ty.split(":"))
                    now = datetime.now()
                    year = now.year if mon <= now.month else now.year - 1
                    mtime = datetime(year, mon, day, hh, mm)
                else:
                    mtime = datetime(int(ty), mon, day)
            except ValueError:
                mtime = None
        if name in (".", ".."):
            return None
        return RemoteEntry(name=name, path=rjoin(base, name), is_dir=kind == "d",
                           size=int(m.group("size")), mtime=mtime)
    m = _DOS_RE.match(line)
    if m:
        name = m.group("name")
        if name in (".", ".."):
            return None
        is_dir = m.group("sz").upper() == "<DIR>"
        return RemoteEntry(name=name, path=rjoin(base, name), is_dir=is_dir,
                           size=0 if is_dir else int(m.group("sz")))
    # Неизвестный формат: считаем последнее слово именем.
    parts = line.split()
    if not parts:
        return None
    name = parts[-1]
    if name in (".", ".."):
        return None
    return RemoteEntry(name=name, path=rjoin(base, name), is_dir=line.startswith("d"))


def _parse_mlsd_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None


# ---------------------------------------------------------------- клиент

ProgressCb = Callable[[int], None]


class FtpClient:
    """Одно FTP-соединение. Все методы потокобезопасны (сериализуются блокировкой)."""

    def __init__(self, config: ConnectionConfig, retries: int = 2):
        self.config = config
        self.retries = retries
        self._ftp: ftplib.FTP | None = None
        self._lock = threading.RLock()
        self._mlsd_supported: bool | None = None
        self.welcome = ""

    # ---- соединение
    @property
    def connected(self) -> bool:
        return self._ftp is not None

    def connect(self) -> None:
        with self._lock:
            self._close_quietly()
            ftp = ftplib.FTP(timeout=CONNECT_TIMEOUT, encoding="utf-8")
            try:
                self.welcome = ftp.connect(self.config.host, int(self.config.port))
                user = self.config.username or "anonymous"
                password = self.config.password or ("" if self.config.username else "anonymous@")
                ftp.login(user, password)
                ftp.set_pasv(self.config.passive)
                try:
                    ftp.voidcmd("TYPE I")
                except ftplib.all_errors:
                    pass
                if ftp.sock is not None:
                    ftp.sock.settimeout(IO_TIMEOUT)
                ftp.timeout = IO_TIMEOUT
            except BaseException:
                try:
                    ftp.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            self._ftp = ftp

    def close(self) -> None:
        with self._lock:
            if self._ftp is not None:
                try:
                    self._ftp.quit()
                except Exception:  # noqa: BLE001
                    pass
            self._close_quietly()

    def _close_quietly(self) -> None:
        if self._ftp is not None:
            try:
                self._ftp.close()
            except Exception:  # noqa: BLE001
                pass
        self._ftp = None

    def reset(self) -> None:
        """Сбросить соединение (после отмены передачи оно рассинхронизировано)."""
        with self._lock:
            self._close_quietly()

    def _ensure(self) -> ftplib.FTP:
        if self._ftp is None:
            self.connect()
        assert self._ftp is not None
        return self._ftp

    def _run(self, fn: Callable[[ftplib.FTP], object]):
        """Выполнить операцию; при обрыве соединения переподключиться и повторить."""
        with self._lock:
            last: BaseException | None = None
            for attempt in range(self.retries + 1):
                try:
                    return fn(self._ensure())
                except ftplib.error_perm:
                    raise
                except Cancelled:
                    raise
                except NETWORK_ERRORS as exc:
                    last = exc
                    self._close_quietly()
                    if attempt < self.retries:
                        time.sleep(0.5 * (attempt + 1))
                        continue
            raise ConnectionLost(friendly_error(last) if last else "Соединение потеряно")

    # ---- служебное
    def noop(self) -> None:
        with self._lock:
            ftp = self._ensure()
            ftp.voidcmd("NOOP")

    def pwd(self) -> str:
        return self._run(lambda f: f.pwd())  # type: ignore[return-value]

    # ---- листинг
    def list_dir(self, path: str) -> list[RemoteEntry]:
        path = rnorm(path)

        def op(ftp: ftplib.FTP) -> list[RemoteEntry]:
            if self._mlsd_supported is not False:
                try:
                    entries = []
                    for name, facts in ftp.mlsd(path, facts=["type", "size", "modify"]):
                        t = facts.get("type", "").lower()
                        if t in ("cdir", "pdir") or name in (".", ".."):
                            continue
                        entries.append(RemoteEntry(
                            name=name, path=rjoin(path, name), is_dir=t == "dir",
                            size=int(facts.get("size") or 0),
                            mtime=_parse_mlsd_time(facts.get("modify"))))
                    self._mlsd_supported = True
                    return entries
                except ftplib.error_perm as exc:
                    if str(exc)[:3] in ("500", "501", "502", "504") and self._mlsd_supported is None:
                        self._mlsd_supported = False
                    else:
                        raise
            lines: list[str] = []
            ftp.cwd(path)
            ftp.retrlines("LIST", lines.append)
            result = []
            for line in lines:
                e = parse_list_line(line, path)
                if e:
                    result.append(e)
            return result

        entries = self._run(op)
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries  # type: ignore[return-value]

    def exists(self, path: str) -> bool:
        path = rnorm(path)
        if path == "/":
            return True
        parent, name = rparent(path), rname(path)
        try:
            return any(e.name == name for e in self.list_dir(parent))
        except ftplib.error_perm:
            return False

    def is_dir(self, path: str) -> bool:
        path = rnorm(path)
        if path == "/":
            return True
        try:
            for e in self.list_dir(rparent(path)):
                if e.name == rname(path):
                    return e.is_dir
        except ftplib.error_perm:
            pass
        return False

    def walk_files(self, path: str) -> Iterator[RemoteEntry]:
        """Рекурсивно перечислить все файлы и папки (папки — перед содержимым)."""
        stack = [rnorm(path)]
        while stack:
            current = stack.pop()
            for e in self.list_dir(current):
                yield e
                if e.is_dir:
                    stack.append(e.path)

    # ---- изменение
    def mkdir(self, path: str) -> None:
        self._run(lambda f: f.mkd(rnorm(path)))

    def makedirs(self, path: str, known: set[str] | None = None) -> None:
        """Создать папку со всеми родителями. known — уже созданные/существующие папки
        (общий набор на серию вызовов, чтобы не повторять MKD для общих родителей)."""
        path = rnorm(path)
        if path == "/":
            return
        parts = [p for p in path.split("/") if p]
        current = "/"
        for part in parts:
            current = rjoin(current, part)
            if known is not None and current in known:
                continue
            try:
                self._run(lambda f, c=current: f.mkd(c))
            except ftplib.error_perm:
                pass  # уже существует (или корень виртуальной ФС DBI)
            if known is not None:
                known.add(current)

    def delete_file(self, path: str) -> None:
        self._run(lambda f: f.delete(rnorm(path)))

    def rmdir(self, path: str) -> None:
        self._run(lambda f: f.rmd(rnorm(path)))

    def delete_recursive(self, path: str, cancel: threading.Event | None = None,
                         on_item: Callable[[str], None] | None = None) -> None:
        path = rnorm(path)
        dirs: list[str] = [path]
        files: list[str] = []
        for e in self.walk_files(path):
            if cancel and cancel.is_set():
                raise Cancelled()
            (dirs if e.is_dir else files).append(e.path)
        for p in files:
            if cancel and cancel.is_set():
                raise Cancelled()
            self.delete_file(p)
            if on_item:
                on_item(p)
        # Удаляем папки от самых глубоких к корню.
        for p in sorted(dirs, key=lambda x: x.count("/"), reverse=True):
            self.rmdir(p)

    def delete(self, entry_path: str, is_dir: bool, cancel: threading.Event | None = None) -> None:
        if is_dir:
            self.delete_recursive(entry_path, cancel)
        else:
            self.delete_file(entry_path)

    def rename(self, src: str, dst: str) -> None:
        self._run(lambda f: f.rename(rnorm(src), rnorm(dst)))

    # ---- передача файлов
    def upload_file(self, local_path: str, remote_path: str, progress: ProgressCb | None = None,
                    cancel: threading.Event | None = None) -> None:
        remote_path = rnorm(remote_path)

        def callback(block: bytes) -> None:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            if progress:
                progress(len(block))

        with self._lock:
            ftp = self._ensure()
            try:
                with open(local_path, "rb") as fh:
                    ftp.storbinary(f"STOR {remote_path}", fh, BLOCK_SIZE, callback)
            except Cancelled:
                self._close_quietly()
                raise
            except NETWORK_ERRORS as exc:
                self._close_quietly()
                raise ConnectionLost(friendly_error(exc)) from exc

    def download_file(self, remote_path: str, local_path: str, progress: ProgressCb | None = None,
                      cancel: threading.Event | None = None, resume: bool = False) -> None:
        remote_path = rnorm(remote_path)
        offset = 0
        if resume and os.path.exists(local_path):
            offset = os.path.getsize(local_path)

        with self._lock:
            ftp = self._ensure()
            mode = "ab" if offset else "wb"
            try:
                with open(local_path, mode) as fh:
                    def callback(block: bytes) -> None:
                        if cancel is not None and cancel.is_set():
                            raise Cancelled()
                        fh.write(block)
                        if progress:
                            progress(len(block))

                    try:
                        ftp.retrbinary(f"RETR {remote_path}", callback, BLOCK_SIZE,
                                       rest=offset or None)
                    except ftplib.error_perm as exc:
                        # Сервер не поддерживает докачку — начинаем заново.
                        if offset and str(exc)[:3] in ("500", "501", "502", "504", "550"):
                            fh.seek(0)
                            fh.truncate()
                            if progress:
                                progress(-offset)
                            ftp.retrbinary(f"RETR {remote_path}", callback, BLOCK_SIZE)
                        else:
                            raise
            except Cancelled:
                self._close_quietly()
                raise
            except NETWORK_ERRORS as exc:
                self._close_quietly()
                raise ConnectionLost(friendly_error(exc)) from exc


    # ---- небольшие файлы целиком и фрагменты
    def read_bytes(self, remote_path: str, limit: int = 8 * 1024 * 1024) -> bytes:
        """Прочитать небольшой файл целиком (текстовые настройки, читы)."""
        return self.read_range(remote_path, 0, limit, whole=True)

    def read_range(self, remote_path: str, offset: int, length: int, whole: bool = False) -> bytes:
        """Прочитать length байт с позиции offset (REST + RETR, затем обрыв передачи).

        Нужен для заголовков .nro: иконку и версию не приходится скачивать вместе с файлом.
        """
        remote_path = rnorm(remote_path)
        with self._lock:
            ftp = self._ensure()
            buf = bytearray()
            complete = False
            try:
                ftp.voidcmd("TYPE I")  # LIST переключает сервер в ASCII, а REST требует двоичный
                conn = ftp.transfercmd(f"RETR {remote_path}", rest=offset or None)
                try:
                    conn.settimeout(IO_TIMEOUT)
                    while len(buf) < length:
                        chunk = conn.recv(min(BLOCK_SIZE, length - len(buf)))
                        if not chunk:
                            complete = True
                            break
                        buf += chunk
                finally:
                    conn.close()
            except ftplib.error_perm:
                raise
            except NETWORK_ERRORS as exc:
                self._close_quietly()
                raise ConnectionLost(friendly_error(exc)) from exc
            # Сервер отвечает 226 (файл передан до конца) или 426 (передачу оборвали мы).
            try:
                if ftp.sock is not None:
                    ftp.sock.settimeout(5)
                ftp.voidresp()
            except (ftplib.error_temp, ftplib.error_perm, ftplib.error_reply):
                pass  # 426/451 после обрыва передачи — ожидаемо
            except NETWORK_ERRORS:
                self._close_quietly()  # ответа нет — соединение рассинхронизировано
            finally:
                if self._ftp is not None and ftp.sock is not None:
                    ftp.sock.settimeout(IO_TIMEOUT)
            if whole and not complete and len(buf) >= length:
                raise FtpError("Файл слишком большой")
            return bytes(buf)

    def write_bytes(self, remote_path: str, data: bytes) -> None:
        import io
        remote_path = rnorm(remote_path)
        self._run(lambda f: f.storbinary(f"STOR {remote_path}", io.BytesIO(data), BLOCK_SIZE))


def detect_sd_root(client: FtpClient) -> str:
    """Определить, где на сервере лежит SD-карта.

    DBI в режиме FTP показывает виртуальные корневые папки вида «1: SD Card»,
    а ftpd / sys-ftpd отдают корень SD-карты прямо как «/».
    """
    try:
        entries = client.list_dir("/")
    except Exception:  # noqa: BLE001
        return "/"
    names = {e.name for e in entries}
    if {"atmosphere", "switch", "Nintendo"} & names:
        return "/"
    for e in entries:
        if e.is_dir and "sd card" in e.name.lower() and "install" not in e.name.lower():
            return e.path
    for e in entries:
        if e.is_dir and e.name.lower() in ("sdmc", "sdmc:", "sd"):
            return e.path
    return "/"


# ---------------------------------------------------------------- режимы DBI

MODE_SD = "sd"            # DBI отдаёт файлы SD-карты
MODE_INSTALL = "install"  # DBI устанавливает загруженные файлы

# Папки, по которым корень SD-карты узнаётся однозначно.
SD_MARKERS = {"atmosphere", "nintendo", "switch", "emummc", "bootloader", "jksv", "themes",
              "config", "sxos", "tinfoil", "dbi"}


def detect_mode(client: FtpClient, port: int = 0) -> tuple[str, str, list[str]]:
    """Определить режим DBI по содержимому корня: (режим, корень SD, имена в корне).

    Порт для этого не годится: DBI в обоих режимах может работать на одном порту.
    Режим SD узнаём по типичным папкам карты в корне. Если папок в корне нет
    совсем, это режим установки: у настоящей SD-карты всегда есть хотя бы Nintendo.
    """
    try:
        entries = client.list_dir("/")
    except Exception:  # noqa: BLE001
        entries = None
    return classify_root(client, entries)


def probe_mode(client: FtpClient) -> tuple[str, str, list[str]]:
    """Как detect_mode, но обрыв связи не выдаётся за режим установки, а пробрасывается."""
    try:
        entries = client.list_dir("/")
    except ftplib.error_perm:  # сервер ответил «нельзя» (5xx): так бывает в режиме установки
        entries = None
    # Всё остальное (обрыв, сервер выключен, таймаут) — это потеря связи, не смена режима.
    return classify_root(client, entries)


def classify_root(client: FtpClient, entries: list | None) -> tuple[str, str, list[str]]:
    names = [("[папка] " if e.is_dir else "") + e.name for e in entries or []]
    if entries is None:
        return MODE_INSTALL, "/", ["(корень не читается)"]
    lower = {e.name.lower() for e in entries}
    if lower & SD_MARKERS:
        return MODE_SD, "/", names
    for e in entries:
        if e.is_dir and "sd card" in e.name.lower() and "install" not in e.name.lower():
            return MODE_SD, e.path, names
    if not any(e.is_dir for e in entries):
        return MODE_INSTALL, "/", names
    return MODE_SD, detect_sd_root(client), names
