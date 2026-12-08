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

    def _dump_heights(widget, depth: int = 0) -> None:
        """Какие виджеты задают минимальную высоту окна (для отладки вёрстки на Windows)."""
        from gi.repository import Gtk

        minimum = widget.measure(Gtk.Orientation.VERTICAL, -1)[0]
        if minimum >= 300 or depth < 4:
            print(f"{'  ' * depth}{minimum:4d} {widget.get_name()} {widget.get_css_classes()[:3]}")
        if depth < 12 and (minimum >= 300 or depth < 4):
            child = widget.get_first_child()
            while child is not None:
                if child.get_visible():
                    _dump_heights(child, depth + 1)
                child = child.get_next_sibling()

    def _smoke_quit() -> bool:
        app = Gio.Application.get_default()
        ok = app is not None and getattr(app, "window", None) is not None
        if ok:
            print("Минимальные высоты:")
            _dump_heights(app.window)
        if sys.platform == "win32":
            # USB (MTP): библиотеки WPD и comtypes попали в сборку и работают.
            from nxdock.core import wpd
            try:
                devices = wpd._COM.call(lambda: wpd._COM.api.list_devices())
                print("WPD OK", devices, flush=True)
            except Exception as exc:  # noqa: BLE001
                print("WPD FAIL", repr(exc), flush=True)
        print("SMOKE", "OK" if ok else "NO WINDOW", flush=True)
        if not ok:
            os._exit(3)
        app.quit()
        return False

    GLib.timeout_add_seconds(int(os.environ.get("NXDOCK_SMOKE_SECONDS", "8")), _smoke_quit)

from nxdock.app import main  # noqa: E402

sys.exit(main())
