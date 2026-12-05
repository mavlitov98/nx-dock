"""Запуск блокирующих операций в фоне с возвратом результата в главный поток GTK."""

from __future__ import annotations

import logging
import threading
import traceback
from typing import Any, Callable

from gi.repository import GLib

log = logging.getLogger(__name__)


def run_async(func: Callable[[], Any],
              on_done: Callable[[Any], None] | None = None,
              on_error: Callable[[BaseException], None] | None = None) -> threading.Thread:
    """Выполнить func в фоновом потоке; колбэки вызываются в главном потоке."""

    def worker() -> None:
        try:
            result = func()
        except BaseException as exc:  # noqa: BLE001
            log.debug("Ошибка фоновой задачи:\n%s", traceback.format_exc())
            if on_error is not None:
                GLib.idle_add(_call_once, on_error, exc)
            else:
                log.error("Необработанная ошибка фоновой задачи: %s", exc)
            return
        if on_done is not None:
            GLib.idle_add(_call_once, on_done, result)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


def _call_once(cb: Callable[[Any], None], arg: Any) -> bool:
    try:
        cb(arg)
    except Exception:  # noqa: BLE001
        log.exception("Ошибка в колбэке")
    return GLib.SOURCE_REMOVE


def idle(func: Callable[..., Any], *args: Any) -> None:
    """Выполнить функцию в главном потоке."""

    def wrapper() -> bool:
        try:
            func(*args)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка в idle-обработчике")
        return GLib.SOURCE_REMOVE

    GLib.idle_add(wrapper)
