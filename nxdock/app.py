"""Точка входа приложения."""

from __future__ import annotations

import logging
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import APP_ID, APP_NAME  # noqa: E402
from .core.paths import DATA_DIR, ensure_dirs  # noqa: E402


class NXDockApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        GLib.set_application_name(APP_NAME)
        self.window = None
        self.ctx = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        # Игровой лаунчер — всегда тёмная тема.
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        display = Gdk.Display.get_default()
        provider = Gtk.CssProvider()
        provider.load_from_path(str(DATA_DIR / "style.css"))
        Gtk.StyleContext.add_provider_for_display(display, provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        # Иконка приложения доступна, даже если оно не установлено в систему.
        Gtk.IconTheme.get_for_display(display).add_search_path(str(DATA_DIR / "icons"))
        Gtk.Window.set_default_icon_name(APP_ID)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_a: self.window and self.window.close())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self) -> None:
        if self.window is None:
            from .ui.context import AppContext
            from .ui.window import MainWindow

            ensure_dirs()
            self.ctx = AppContext.create()
            self.window = MainWindow(self, self.ctx)
            self.window.connect_page.autoconnect()
        self.window.present()

    def do_shutdown(self) -> None:
        if self.ctx is not None:
            self.ctx.transfers.cancel_all()
            self.ctx.settings.save()
            if self.ctx.session.client is not None:
                self.ctx.session.client.reset()
        Adw.Application.do_shutdown(self)


def main() -> int:
    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("NXDOCK_DEBUG") else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = NXDockApp()
    return app.run(sys.argv)
