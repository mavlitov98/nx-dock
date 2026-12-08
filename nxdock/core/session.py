"""Сессия подключения к консоли: состояние, keep-alive и автоматическое переподключение."""

from __future__ import annotations

import logging
from enum import IntEnum
from typing import Any, Callable

from gi.repository import GLib, GObject

from .ftp_client import (MODE_INSTALL, MODE_SD, ConnectionConfig, ConnectionLost, FtpClient,
                         NETWORK_ERRORS, detect_mode, friendly_error,
                         probe_mode)
from .paths import CACHE_DIR, IS_WINDOWS, rnorm
from .settings import Settings
from .tasks import run_async
from .usb_client import USB_HOST, UsbClient, detect_install_root, find_devices, mount_volume

log = logging.getLogger(__name__)

# Каждые несколько секунд перечитываем корень: так и держим соединение, и замечаем,
# что в DBI переключили режим (файлы SD ↔ установка игр). Пока идут передачи — только NOOP.
KEEPALIVE_SECONDS = 5
MAX_BACKOFF = 5


DIAGNOSTICS_FILE = CACHE_DIR / "last_connection.txt"


def write_diagnostics(host: str, port: int, welcome: str, mode: str, names: list[str]) -> None:
    """Сохранить, что сервер показал при подключении (для проверки распознавания режима)."""
    from datetime import datetime
    label = "установка игр" if mode == MODE_INSTALL else "файлы SD-карты"
    lines = [f"Время: {datetime.now():%Y-%m-%d %H:%M:%S}", f"Сервер: {host}:{port}",
             f"Приветствие: {welcome}", f"Определён режим: {label}",
             f"Корень ({len(names)}):"] + [f"  {n}" for n in names]
    try:
        DIAGNOSTICS_FILE.parent.mkdir(parents=True, exist_ok=True)
        DIAGNOSTICS_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


class State(IntEnum):
    DISCONNECTED = 0
    CONNECTING = 1
    CONNECTED = 2
    RECONNECTING = 3
    WAITING = 4  # консоль не отвечает — ждём, когда в DBI запустят FTP-сервер


STATE_LABELS = {
    State.DISCONNECTED: "Не подключено",
    State.CONNECTING: "Подключение…",
    State.CONNECTED: "Подключено",
    State.RECONNECTING: "Переподключение…",
    State.WAITING: "Ожидание консоли…",
}

# Как часто пробовать подключиться, пока ждём консоль (и максимум паузы при переподключении).
WAIT_RETRY_SECONDS = 3


class Session(GObject.Object):
    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        "error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # Генерируется, когда содержимое консоли могло измениться (после передачи и т. п.)
        "remote-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # Режим DBI сменился без разрыва (или при переподключении): аргумент — новый режим
        "mode-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    def __init__(self, settings: Settings):
        super().__init__()
        self.settings = settings
        self.state = State.DISCONNECTED
        self.client: FtpClient | None = None
        self.sd_root = "/"
        self.mode = MODE_SD
        # Куда загружать игры для установки: «/» в режиме установки по FTP,
        # папка «… SD Card install» по USB (там SD-карта и установка доступны сразу).
        self.install_root = ""
        self.usb_uri = ""
        self.usb_name = ""
        self.server_info = ""
        self._keepalive_id = 0
        self._reconnect_id = 0
        self._backoff = 2
        self._user_disconnected = True
        self._generation = 0  # защита от устаревших колбэков
        # Заняты ли передачи (подставляет AppContext): тогда корень не перечитываем.
        self.is_busy: Callable[[], bool] = lambda: False

    # ------------------------------------------------------------ свойства
    @property
    def is_connected(self) -> bool:
        return self.state == State.CONNECTED

    @property
    def sd_ready(self) -> bool:
        """Подключено в режиме просмотра SD-карты (файлы, моды, сохранения)."""
        return self.state == State.CONNECTED and self.mode == MODE_SD

    @property
    def install_ready(self) -> bool:
        """Можно устанавливать игры (режим установки по FTP или подключение по USB)."""
        return self.state == State.CONNECTED and bool(self.install_root)

    @property
    def is_usb(self) -> bool:
        return self.settings.transport == "usb"

    @property
    def address(self) -> str:
        """Подпись подключения для статуса."""
        if self.is_usb:
            return f"USB · {self.usb_name}" if self.usb_name else "USB-кабель"
        return f"{self.settings.host}:{self.settings.port}"

    def make_config(self) -> ConnectionConfig:
        s = self.settings
        if self.is_usb:
            return ConnectionConfig(host=self.usb_uri or USB_HOST, port=0)
        return ConnectionConfig(host=s.host.strip(), port=int(s.port), username=s.username,
                                password=s.password, passive=s.passive_mode)

    def _make_client(self) -> FtpClient:
        config = self.make_config()
        if not self.is_usb:
            return FtpClient(config)
        if IS_WINDOWS:
            from . import wpd
            from .mtp_client import MtpClient
            return MtpClient(config, wpd.open_device)  # type: ignore[return-value]
        return UsbClient(config)  # type: ignore[return-value]

    def new_client(self) -> FtpClient:
        """Отдельное соединение (для передач файлов)."""
        return self._make_client()

    def sd(self, *parts: str) -> str:
        """Путь относительно корня SD-карты."""
        path = self.sd_root.rstrip("/")
        for p in parts:
            path += "/" + p.strip("/")
        return rnorm(path)

    def _set_state(self, state: State) -> None:
        if state != self.state:
            self.state = state
            self.emit("state-changed", int(state))

    # ------------------------------------------------------------ подключение
    def open_connection(self, on_done: Callable[[bool], None] | None = None,
                        quiet: bool = False) -> None:
        """Подключиться. Если консоль не отвечает и включено авто-восстановление —
        не сдаёмся: состояние WAITING и тихие повторы, пока DBI не запустит FTP-сервер."""
        if self.state in (State.CONNECTING,):
            return
        self._cancel_reconnect()
        self._user_disconnected = False
        self._generation += 1
        self._set_state(State.CONNECTING)
        self._try_connect(self._generation, on_done, quiet)

    def _try_connect(self, gen: int, on_done: Callable[[bool], None] | None,
                     quiet: bool) -> None:
        if self.is_usb:
            self._find_usb(lambda err: self._try_connect_now(gen, on_done, quiet, err))
        else:
            self._try_connect_now(gen, on_done, quiet, "")

    def _find_usb(self, then: Callable[[str], None]) -> None:
        """Найти консоль среди MTP-устройств и подключить её том (главный поток)."""
        if IS_WINDOWS:
            # Windows Portable Devices: первый поиск может занять пару секунд — в фоне.
            from . import wpd
            run_async(wpd.find_devices, lambda devs: self._use_usb_devices(devs, then),
                      lambda _exc: self._use_usb_devices([], then))
            return
        self._use_usb_devices(find_devices(), then)

    def _use_usb_devices(self, devices: list, then: Callable[[str], None]) -> None:
        if not devices:
            self.usb_uri = ""
            then("Консоль не найдена по USB. Подключите Switch кабелем и выберите в DBI "
                 "«Запустить\u00a0MTP-\u2060соединение».")
            return
        name, uri, volume = devices[0]
        self.usb_name = name
        if uri and volume is None:
            self.usb_uri = uri
            then("")
            return

        def mounted(root_uri: str | None, error: str) -> None:
            self.usb_uri = root_uri or uri
            then("" if root_uri else (error or "Не удалось открыть консоль по USB"))

        mount_volume(volume, mounted)

    def _try_connect_now(self, gen: int, on_done: Callable[[bool], None] | None,
                         quiet: bool, error: str) -> None:
        client = self._make_client()
        usb = self.is_usb

        def work() -> tuple[str, str, str, str]:
            if error:
                raise ConnectionLost(error)
            client.connect()
            mode, root, names = detect_mode(client)
            if mode == MODE_SD and self.settings.sd_root.strip():
                root = self.settings.sd_root.strip()
            install = detect_install_root(client) if usb else ("/" if mode == MODE_INSTALL else "")
            if usb:
                write_diagnostics("USB", 0, client.welcome, mode, names)
            else:
                write_diagnostics(self.settings.host, self.settings.port, client.welcome,
                                  mode, names)
            return mode, root, client.welcome, install

        def done(res: tuple[str, str, str]) -> None:
            if gen != self._generation or self._user_disconnected:
                client.close()
                return
            self.client = client
            self.mode = res[0]
            self.sd_root = rnorm(res[1])
            self.server_info = res[2] or ""
            self.install_root = res[3]
            self._backoff = 2
            self._set_state(State.CONNECTED)
            self._start_keepalive()
            if not usb:
                self.settings.remember_host()
            self.settings.save()
            if on_done:
                on_done(True)

        def fail(exc: BaseException) -> None:
            client.close()
            if gen != self._generation or self._user_disconnected:
                return
            if not quiet:
                self.emit("error", friendly_error(exc))
            if on_done:
                on_done(False)
            if self.settings.auto_reconnect:
                self._set_state(State.WAITING)
                self._reconnect_id = GLib.timeout_add_seconds(
                    WAIT_RETRY_SECONDS, self._wait_tick, gen)
            else:
                self._set_state(State.DISCONNECTED)

        run_async(work, done, fail)

    def _wait_tick(self, gen: int) -> bool:
        self._reconnect_id = 0
        if gen == self._generation and not self._user_disconnected:
            self._try_connect(gen, None, True)
        return GLib.SOURCE_REMOVE

    def close_connection(self) -> None:
        self._user_disconnected = True
        self._generation += 1
        self._cancel_reconnect()
        self._stop_keepalive()
        client, self.client = self.client, None
        if client is not None:
            run_async(client.close)
        self._set_state(State.DISCONNECTED)

    # ------------------------------------------------------------ keep-alive / reconnect
    def _start_keepalive(self) -> None:
        self._stop_keepalive()
        self._keepalive_id = GLib.timeout_add_seconds(KEEPALIVE_SECONDS, self._keepalive_tick)

    def _stop_keepalive(self) -> None:
        if self._keepalive_id:
            GLib.source_remove(self._keepalive_id)
            self._keepalive_id = 0

    def _keepalive_tick(self) -> bool:
        client = self.client
        if client is None or self.state != State.CONNECTED:
            self._keepalive_id = 0
            return GLib.SOURCE_REMOVE
        gen = self._generation

        check_mode = not self.is_busy()

        def ping() -> tuple[str, str] | None:
            # Не мешаем идущей операции: если соединение занято — оно и так живо.
            if not client._lock.acquire(blocking=False):  # noqa: SLF001
                return None
            try:
                if check_mode:
                    mode, root, _names = probe_mode(client)
                    return mode, root
                client.noop()
                return None
            finally:
                client._lock.release()  # noqa: SLF001

        def done(res: tuple[str, str] | None) -> None:
            if res is not None and gen == self._generation and self.state == State.CONNECTED:
                self._apply_mode(*res)

        def failed(exc: BaseException) -> None:
            if gen == self._generation:
                log.info("Keep-alive не прошёл: %s", exc)
                self.connection_lost(friendly_error(exc))

        run_async(ping, done, failed)
        return GLib.SOURCE_CONTINUE

    def _apply_mode(self, mode: str, root: str) -> None:
        """Обновить режим DBI; страницы перестраиваются по сигналу state-changed."""
        if mode == MODE_SD and self.settings.sd_root.strip():
            root = self.settings.sd_root.strip()
        if mode == self.mode and (mode != MODE_SD or rnorm(root) == self.sd_root):
            return
        log.info("Режим DBI сменился: %s → %s", self.mode, mode)
        self.mode = mode
        self.sd_root = rnorm(root)
        if not self.is_usb:
            self.install_root = "/" if mode == MODE_INSTALL else ""
        self.emit("state-changed", int(self.state))
        self.emit("mode-changed", mode)

    def connection_lost(self, message: str = "") -> None:
        """Вызывается при обнаружении обрыва связи."""
        if self._user_disconnected or self.state in (State.RECONNECTING, State.DISCONNECTED):
            return
        self._stop_keepalive()
        if self.client is not None:
            self.client.reset()
        if message:
            self.emit("error", message)
        if self.settings.auto_reconnect and self.is_usb:
            # По USB консоль могли отключить и подключить снова — ищем устройство заново.
            self._set_state(State.RECONNECTING)
            self._reconnect_id = GLib.timeout_add_seconds(
                WAIT_RETRY_SECONDS, self._wait_tick, self._generation)
        elif self.settings.auto_reconnect:
            self._set_state(State.RECONNECTING)
            self._schedule_reconnect()
        else:
            self._set_state(State.DISCONNECTED)

    def _schedule_reconnect(self) -> None:
        self._cancel_reconnect()
        delay = self._backoff
        self._backoff = min(self._backoff * 2, MAX_BACKOFF)
        self._reconnect_id = GLib.timeout_add_seconds(delay, self._reconnect_tick)

    def _cancel_reconnect(self) -> None:
        if self._reconnect_id:
            GLib.source_remove(self._reconnect_id)
            self._reconnect_id = 0

    def _reconnect_tick(self) -> bool:
        self._reconnect_id = 0
        if self._user_disconnected:
            return GLib.SOURCE_REMOVE
        gen = self._generation
        client = self.client or self._make_client()
        client.config = self.make_config()

        def work() -> tuple[str, str]:
            client.connect()
            # После переподключения режим мог смениться: DBI перезапускает сервер при смене.
            mode, root, _names = probe_mode(client)
            return mode, root

        def done(res: tuple[str, str]) -> None:
            if gen != self._generation or self._user_disconnected:
                return
            self.client = client
            self._backoff = 2
            self._set_state(State.CONNECTED)
            self._apply_mode(*res)
            self._start_keepalive()
            self.emit("remote-changed", "/")

        def fail(exc: BaseException) -> None:
            if gen != self._generation or self._user_disconnected:
                return
            log.info("Переподключение не удалось: %s", exc)
            self._schedule_reconnect()

        run_async(work, done, fail)
        return GLib.SOURCE_REMOVE

    # ------------------------------------------------------------ выполнение операций
    def run(self, op: Callable[[FtpClient], Any],
            on_done: Callable[[Any], None] | None = None,
            on_error: Callable[[BaseException], None] | None = None) -> None:
        """Выполнить операцию на основном соединении в фоне."""
        client = self.client
        if client is None or self.state != State.CONNECTED:
            if on_error:
                GLib.idle_add(lambda: (on_error(ConnectionLost("Нет подключения к консоли")), False)[1])
            return

        def fail(exc: BaseException) -> None:
            if isinstance(exc, ConnectionLost) or isinstance(exc, NETWORK_ERRORS):
                self.connection_lost(friendly_error(exc))
            if on_error:
                on_error(exc)

        run_async(lambda: op(client), on_done, fail)

    def notify_changed(self, path: str) -> None:
        self.emit("remote-changed", path)

