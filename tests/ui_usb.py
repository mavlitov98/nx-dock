"""Тест подключения по USB (DBI → MTP responder) без настоящей консоли.

Консоль имитируется локальной папкой с деревом DBI («1: SD Card», «4: SD Card install»…):
UsbClient работает с ней через GIO так же, как с mtp://. Поиск устройства подменён.
Перенос папок проверяется и в «MTP-варианте» — когда сервер не умеет move.

Запуск: GDK_BACKEND=broadway BROADWAY_DISPLAY=:7 XDG_CONFIG_HOME=… python3 tests/ui_usb.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_switch_server import build_tree  # noqa: E402

ROOT = Path(tempfile.mkdtemp(prefix="nxdock-usb-"))
build_tree(ROOT)
(ROOT / "4: SD Card install").mkdir()
(ROOT / "5: NAND install").mkdir()
WORK = Path(tempfile.mkdtemp(prefix="nxdock-usb-games-"))

cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "nxdock"
cfg.mkdir(parents=True, exist_ok=True)
(cfg / "settings.json").write_text(json.dumps({
    "host": "192.168.0.99", "port": 5000, "transport": "usb", "auto_connect": True,
    "download_covers": False}))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

import nxdock.core.session as session_mod  # noqa: E402
from nxdock.app import NXDockApp  # noqa: E402

DEVICE = [("Nintendo Switch (DBI)", Gio.File.new_for_path(str(ROOT)).get_uri(), None)]
session_mod.find_devices = lambda: list(DEVICE)

# NX_USB_BACKEND=wpd — путь Windows: MtpClient и поиск в фоне, вместо Windows Portable
# Devices — фальшивое MTP-устройство поверх той же папки (без переименования).
if os.environ.get("NX_USB_BACKEND") == "wpd":
    from mtp_fake import FakeMtpDevice

    import nxdock.core.wpd as wpd_mod
    session_mod.IS_WINDOWS = True
    wpd_mod.find_devices = lambda: [(d[0], "fake-switch", None) for d in DEVICE]
    wpd_mod.open_device = lambda _id: FakeMtpDevice(ROOT, can_rename=False)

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
def t_connected():
    s = app.ctx.session
    check("подключено по USB", s.sd_ready and s.is_usb, f"{s.state} {s.mode}")
    check("корень SD — «1: SD Card»", s.sd_root == "/1: SD Card", s.sd_root)
    check("папка установки — SD Card install", s.install_root == "/4: SD Card install",
          s.install_root)
    check("статус: USB и имя устройства", app.window.status_sub.get_text().startswith("USB"),
          app.window.status_sub.get_text())
    check("в меню и SD-разделы, и установка игр",
          {"files", "mods", "install", "transfers", "backup"} <= set(visible_nav()),
          str(visible_nav()))
    page = app.window.connect_page
    check("на странице подключения выбран кабель",
          page.transport.get_active_name() == "usb" and not page.ftp_group.get_visible())
    app.window.show_page("connect")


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


@step(800)
def t_shot_connect():
    shot("usb_connect")
    app.window.show_page("mods")


@step(2000)
def t_mods():
    mp = app.window.mods_page
    check("моды прочитаны по USB", len(mp.titles) == 6, str(len(mp.titles)))
    t = next(t for t in mp.titles if t.title_id == "0100152000022000")
    mp.actions.set_enabled(t.title_id, False, lambda *_a: None)


@step(1500)
def t_mod_disabled():
    src = ROOT / "1: SD Card/atmosphere/contents/0100152000022000"
    dst = ROOT / "1: SD Card/atmosphere/contents_disabled/0100152000022000"
    check("мод отключён переносом папок", (dst / "romfs").is_dir() and not (src / "romfs").exists(),
          str(list(dst.iterdir()) if dst.exists() else "нет"))
    # Дальше — как настоящий MTP: перенос между папками не поддерживается.
    orig = Gio.File.move

    def no_move(self, *a, **k):
        raise GLib.Error.new_literal(Gio.io_error_quark(), "Operation not supported",
                                     int(Gio.IOErrorEnum.NOT_SUPPORTED))
    Gio.File.move = no_move
    t_mod_disabled.restore = lambda: setattr(Gio.File, "move", orig)
    app.window.mods_page.actions.set_enabled("0100152000022000", True, lambda *_a: None)


@step(2500)
def t_mod_enabled_fallback():
    t_mod_disabled.restore()
    src = ROOT / "1: SD Card/atmosphere/contents/0100152000022000"
    check("мод включён обратно через копирование (без move)",
          (src / "romfs/UI/menu.szs").is_file() and (src / "exefs/main.npdm").is_file(),
          str(list(src.rglob("*"))))
    (WORK / "Mario Kart 8 Deluxe [0100152000022000][v0].nsp").write_bytes(os.urandom(3 << 20))
    app.window.show_page("install")
    app.window.install_page.install([str(WORK / "Mario Kart 8 Deluxe [0100152000022000][v0].nsp")])


@step(2500)
def t_installed():
    files = sorted(p.name for p in (ROOT / "4: SD Card install").iterdir())
    check("игра загружена в папку установки", files == [
        "Mario Kart 8 Deluxe [0100152000022000][v0].nsp"], str(files))
    app.window.show_page("files")


@step(1500)
def t_files():
    names = [e.name for e in app.window.files_page.remote.entries] \
        if hasattr(app.window.files_page.remote, "entries") else None
    check("«Файлы» открывают SD-карту по USB",
          app.window.files_page.remote.path == "/1: SD Card", app.window.files_page.remote.path)
    if names is not None:
        check("в «Файлах» видны папки SD", "atmosphere" in names, str(names))
    # Консоль отключили от кабеля.
    DEVICE.clear()
    os.rename(ROOT, str(ROOT) + ".gone")


@step(7000)
def t_unplugged():
    s = app.ctx.session
    check("отключение кабеля замечено", s.state in (session_mod.State.RECONNECTING,
                                                    session_mod.State.WAITING), str(s.state))
    os.rename(str(ROOT) + ".gone", ROOT)
    DEVICE.append(("Nintendo Switch (DBI)", Gio.File.new_for_path(str(ROOT)).get_uri(), None))


@step(5000)
def t_replugged():
    s = app.ctx.session
    check("после подключения кабеля — снова на связи", s.sd_ready, str(s.state))
    page = app.window.connect_page
    page.transport.set_active_name("ftp")


@step(1500)
def t_switch_ftp():
    s = app.ctx.session
    page = app.window.connect_page
    check("переключение на Wi-Fi: USB отключён, поля адреса видны",
          not s.is_usb and page.ftp_group.get_visible() and app.ctx.settings.transport == "ftp")
    s.close_connection()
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
ok = sum(1 for _n, r in results if r)
print(f"ИТОГО: {ok}/{len(results)} проверок пройдено")
sys.exit(0 if ok == len(results) else 1)
