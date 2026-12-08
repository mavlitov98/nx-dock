"""Точка входа сборки для Windows (PyInstaller).

У оконной сборки нет консоли: вывод и ошибки пишутся в
%LOCALAPPDATA%\\NX Dock\\nxdock.log — этот файл просят приложить к сообщению об ошибке.

NXDOCK_SMOKE=1 — проверка сборки: окно открывается и через несколько секунд
программа выходит с кодом 0 (или 3, если окно не создалось).
"""

import os
import sys


def _setup_log() -> None:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "NX Dock")
    os.makedirs(folder, exist_ok=True)
    log = open(os.path.join(folder, "nxdock.log"), "w", encoding="utf-8", buffering=1)  # noqa: SIM115
    sys.stdout = sys.stderr = log


if getattr(sys, "frozen", False):
    _setup_log()

if os.environ.get("NXDOCK_SMOKE"):
    from gi.repository import Gio, GLib

    def _smoke_quit() -> bool:
        app = Gio.Application.get_default()
        ok = app is not None and getattr(app, "window", None) is not None
        print("SMOKE", "OK" if ok else "NO WINDOW", flush=True)
        if not ok:
            os._exit(3)
        app.quit()
        return False

    GLib.timeout_add_seconds(int(os.environ.get("NXDOCK_SMOKE_SECONDS", "8")), _smoke_quit)

from nxdock.app import main  # noqa: E402

sys.exit(main())
