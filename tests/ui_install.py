"""Тест распознавания режимов DBI и установки игр.

Нужны два тестовых сервера: SD (NX_SD_PORT) и установки (NX_INSTALL_PORT, корень NX_INSTALL_ROOT).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SD_PORT = int(os.environ["NX_SD_PORT"])
INSTALL_PORT = int(os.environ["NX_INSTALL_PORT"])
INSTALL_ROOT = Path(os.environ["NX_INSTALL_ROOT"])
WORK = Path(tempfile.mkdtemp(prefix="nx-games-"))

cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "nxdock"
cfg.mkdir(parents=True, exist_ok=True)
(cfg / "settings.json").write_text(json.dumps({
    "host": "127.0.0.1", "port": INSTALL_PORT, "auto_connect": True, "download_covers": True}))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from nxdock.app import NXDockApp  # noqa: E402

app = NXDockApp()
app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
results: list[tuple[str, bool]] = []


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


def visible_nav():
    return sorted(k for k, r in app.window.nav_rows.items() if r.get_visible())


steps = []


def step(delay):
    def deco(fn):
        steps.append((delay, fn))
        return fn
    return deco


@step(2500)
def t_install_mode():
    s = app.ctx.session
    check("режим установки распознан", s.install_ready, s.mode)
    check("в меню только Подключение и Установка игр", visible_nav() == ["connect", "install"],
          str(visible_nav()))
    check("открыта страница установки", app.window.stack.get_visible_child_name() == "install")
    (WORK / "Папка игр").mkdir()
    (WORK / "Mario Kart 8 Deluxe [0100152000022000][v0].nsp").write_bytes(os.urandom(2 << 20))
    (WORK / "Папка игр" / "Game Two [0100F2C0115B6000][v0].xci").write_bytes(os.urandom(1 << 20))
    (WORK / "Папка игр" / "readme.txt").write_text("not a game")
    app.window.install_page.install([str(WORK / "Mario Kart 8 Deluxe [0100152000022000][v0].nsp"),
                                     str(WORK / "Папка игр")])


def shot(name):
    out = os.environ.get("NX_SHOTS")
    if not out:
        return
    win = app.window
    snap = Gtk.Snapshot()
    Gtk.WidgetPaintable.new(win).snapshot(snap, win.get_width(), win.get_height())
    node = snap.to_node()
    if node is not None:
        win.get_renderer().render_texture(node, None).save_to_png(os.path.join(out, name + ".png"))


@step(3000)
def t_installed():
    shot("install_page")
    files = sorted(p.name for p in INSTALL_ROOT.iterdir())
    check("игры переданы в корень сервера (файл + папка, без .txt)",
          files == ["Game Two [0100F2C0115B6000][v0].xci",
                    "Mario Kart 8 Deluxe [0100152000022000][v0].nsp"], str(files))
    titles = sorted(j.title for j in app.ctx.transfers.jobs)
    check("названия игр из базы", "Mario Kart 8 Deluxe" in titles, str(titles))
    # Переключаемся на сервер SD.
    app.ctx.session.close_connection()
    app.ctx.settings.port = SD_PORT
    app.ctx.session.open_connection()


@step(2500)
def t_sd_mode():
    s = app.ctx.session
    check("режим SD распознан", s.sd_ready, f"{s.mode} {s.sd_root}")
    check("в меню разделы SD без установки игр",
          visible_nav() == sorted(["connect", "files", "mods", "saves", "homebrew", "backup",
                                   "space", "ultranx", "transfers"]), str(visible_nav()))
    app.window.show_page("mods")


@step(2500)
def t_mods_loaded():
    check("моды загружаются в режиме SD", len(app.window.mods_page.titles) == 6)
    app.ctx.session.close_connection()


@step(500)
def t_disconnected():
    check("без подключения — разделы SD", "install" not in visible_nav())
    app.quit()


def run(i=0):
    if i >= len(steps):
        return
    delay, fn = steps[i]

    def fire():
        try:
            fn()
        except Exception:  # noqa: BLE001
            check(fn.__name__, False, traceback.format_exc())
        run(i + 1)
        return False

    GLib.timeout_add(delay, fire)


app.connect("activate", lambda *_a: GLib.idle_add(
    lambda: (Gtk.Settings.get_default().set_property("gtk-enable-animations", False), run(), False)[-1]))
app.run([sys.argv[0]])
failed = [r for r in results if not r[1]]
print(f"\nИТОГО: {len(results) - len(failed)}/{len(results)} проверок пройдено")
sys.exit(1 if failed else 0)
