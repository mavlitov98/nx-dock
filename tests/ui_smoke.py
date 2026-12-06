"""Смоук-тест интерфейса: запускает приложение, подключается к тестовому FTP,
проходит по страницам и сохраняет скриншоты.

    XDG_CONFIG_HOME=/tmp/x NX_SHOTS=/tmp/shots NX_PORT=2121 python3 tests/ui_smoke.py
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("NXDOCK_DEBUG", "1")
SHOTS = Path(os.environ.get("NX_SHOTS", "/tmp/nx_shots"))
PORT = int(os.environ.get("NX_PORT", "2121"))
WIDTH = int(os.environ.get("NX_W", "1400"))
HEIGHT = int(os.environ.get("NX_H", "900"))

# Готовим настройки до импорта приложения.
cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "nxdock"
cfg.mkdir(parents=True, exist_ok=True)
(cfg / "settings.json").write_text(json.dumps({
    "host": "127.0.0.1", "port": PORT, "auto_connect": True,
    "local_dir": os.environ.get("NX_LOCAL", str(Path.home())),
    "backup_dir": os.environ.get("NX_BACKUP", "/tmp/nx_backup"),
    "download_covers": True,
}))

import gi  # noqa: E402
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk  # noqa: E402

from nxdock.app import NXDockApp  # noqa: E402

SHOTS.mkdir(parents=True, exist_ok=True)
app = NXDockApp()
# Отдельный экземпляр: не передавать управление уже открытому NX Dock.
from gi.repository import Gio as _Gio  # noqa: E402
app.set_flags(app.get_flags() | _Gio.ApplicationFlags.NON_UNIQUE)
errors: list[str] = []


def shot(name: str) -> None:
    win = app.window
    sb = win.split.get_sidebar()
    print("  dbg: collapsed", win.split.get_collapsed(), "show_sidebar", win.split.get_show_sidebar(),
          "sidebar alloc", sb.get_width(), "page", win.stack.get_visible_child_name())
    paintable = Gtk.WidgetPaintable.new(win)
    w, h = win.get_width(), win.get_height()
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, w, h)
    node = snap.to_node()
    if node is None:
        print("empty node for", name)
        return
    tex = win.get_renderer().render_texture(node, None)
    tex.save_to_png(str(SHOTS / f"{name}.png"))
    print("shot", name, w, h, flush=True)


steps: list = []


def step(delay_ms: int):
    def deco(fn):
        steps.append((delay_ms, fn))
        return fn
    return deco


@step(2500)
def s_connect():
    from gi.repository import Gtk as G
    for name in ("connect", "files", "mods", "saves", "transfers"):
        w = app.window.stack.get_child_by_name(name)
        print("  minw", name, w.measure(G.Orientation.HORIZONTAL, -1)[0])
    print("  minw sidebar", app.window.split.get_sidebar().measure(G.Orientation.HORIZONTAL, -1)[0])
    fp = app.window.files_page
    for nm, w in (("local", fp.local), ("remote", fp.remote), ("rail", fp.rail)):
        print("  minw", nm, w.measure(G.Orientation.HORIZONTAL, -1)[0])
    cp = app.window.connect_page
    print("  minw hero", cp.get_first_child().measure(G.Orientation.HORIZONTAL, -1)[0], "cols", cp.columns.measure(G.Orientation.HORIZONTAL, -1)[0])
    print("state:", app.ctx.session.state, "sd_root:", app.ctx.session.sd_root)
    shot("01_connect")


@step(300)
def s_files():
    app.window.show_page("files")


@step(1500)
def s_files_shot():
    shot("02_files")


@step(100)
def s_mods():
    app.window.show_page("mods")


@step(3000)
def s_mods_shot():
    shot("03_mods")
    mp = app.window.mods_page
    if mp.titles:
        mp.open_title(mp.titles[0])


@step(1500)
def s_detail_shot():
    shot("04_mod_detail")
    page = app.window.mods_page.nav.get_visible_page()
    page.views.set_visible_child_name("cheats")


@step(1500)
def s_cheats_shot():
    shot("04b_cheats")
    app.window.mods_page.nav.pop()


@step(100)
def s_saves():
    app.window.show_page("saves")


@step(1500)
def s_saves_shot():
    shot("05_saves")
    # запускаем передачи для страницы передач
    from nxdock.core.transfers import Source
    sd = app.ctx.session.sd_root
    app.ctx.transfers.download([Source(sd + "/big.bin", False)], "/tmp/nx_backup/dl")
    app.ctx.transfers.download([Source(sd + "/atmosphere", True)], "/tmp/nx_backup/dl")
    app.window.show_page("transfers")


@step(700)
def s_transfers_shot():
    shot("06_transfers")


@step(4000)
def s_transfers_done():
    shot("07_transfers_done")
    for j in app.ctx.transfers.jobs:
        print("job", j.title, j.status, j.total_files, j.total_bytes, j.error)


@step(100)
def s_homebrew():
    app.window.show_page("homebrew")


@step(2500)
def s_homebrew_shot():
    shot("09_homebrew")
    app.window.show_page("backup")


@step(1500)
def s_backup_shot():
    shot("10_backup")
    app.window.show_page("space")
    app.window.space_page._toggle_scan()


@step(2500)
def s_space_shot():
    shot("11_space")
    app.window.show_page("ultranx")


@step(4000)
def s_ultranx_shot():
    shot("12_ultranx")


@step(100)
def s_narrow():
    app.window.set_default_size(700, 860)
    print("  bp", app.window.get_current_breakpoint())
    app.window.show_page("files")


@step(1200)
def s_narrow_shot():
    shot("08_narrow_files")
    app.window.show_page("space")


@step(800)
def s_narrow_space():
    shot("13_narrow_space")
    app.window.show_page("ultranx")


@step(800)
def s_narrow_unx():
    shot("14_narrow_ultranx")
    app.window.show_page("mods")
    mp = app.window.mods_page
    if mp.titles:
        mp.open_title(mp.titles[0])


@step(1200)
def s_narrow_detail():
    shot("15_narrow_mod_detail")
    app.window.mods_page.nav.pop()
    app.window.set_default_size(WIDTH, HEIGHT)


@step(200)
def s_quit():
    app.ctx.transfers.cancel_all()
    app.quit()


def run_steps(i: int = 0) -> bool:
    if i >= len(steps):
        return False
    delay, fn = steps[i]

    def fire() -> bool:
        try:
            fn()
        except Exception:  # noqa: BLE001
            errors.append(traceback.format_exc())
            traceback.print_exc()
        run_steps(i + 1)
        return False

    GLib.timeout_add(delay, fire)
    return False


def on_activate(_a):
    def later():
        if app.window is None:
            errors.append("window not created")
            app.quit()
            return False
        app.window.set_default_size(WIDTH, HEIGHT)
        Gtk.Settings.get_default().set_property("gtk-enable-animations", False)
        run_steps()
        return False
    GLib.idle_add(later)


app.connect("activate", on_activate)
rc = app.run([sys.argv[0]])
print("ERRORS:", len(errors))
sys.exit(1 if errors else rc)
