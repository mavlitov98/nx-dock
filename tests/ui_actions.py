"""Функциональный тест действий через реальные объекты интерфейса (без диалогов).

Запуск аналогичен tests/ui_smoke.py; нужен tests/fake_switch_server.py.
Проверяет: файловые операции на консоли, загрузку папки, установку мода с
бэкапом, восстановление мода, бэкап и восстановление сохранения.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PORT = int(os.environ.get("NX_PORT", "2121"))
FTP_ROOT = Path(os.environ["NX_FTP_ROOT"])  # корень тестового сервера на диске
BACKUP = Path(tempfile.mkdtemp(prefix="nx-backup-"))
WORK = Path(tempfile.mkdtemp(prefix="nx-work-"))

cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "nxdock"
cfg.mkdir(parents=True, exist_ok=True)
(cfg / "settings.json").write_text(json.dumps({
    "host": "127.0.0.1", "port": PORT, "auto_connect": True, "local_dir": str(WORK),
    "backup_dir": str(BACKUP), "download_covers": False}))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk  # noqa: E402

from nxdock.app import NXDockApp  # noqa: E402
from nxdock.core.mods import PackageKind, analyze_package  # noqa: E402

SD = FTP_ROOT / "1: SD Card"
app = NXDockApp()
# Отдельный экземпляр: не передавать управление уже открытому NX Dock.
from gi.repository import Gio as _Gio  # noqa: E402
app.set_flags(app.get_flags() | _Gio.ApplicationFlags.NON_UNIQUE)
results: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond), info))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


steps: list = []


def step(delay: int):
    def deco(fn):
        steps.append((delay, fn))
        return fn
    return deco


# ---------------------------------------------------------------- файлы
@step(2500)
def t_connected():
    check("подключение", app.ctx.session.is_connected, app.ctx.session.sd_root)
    app.window.show_page("files")


@step(800)
def t_mkdir():
    remote = app.window.files_page.remote
    check("удалённая панель открыла корень SD", remote.path == "/1: SD Card", remote.path)
    remote._create_folder("Новая папка UI")  # noqa: SLF001


@step(1200)
def t_rename():
    check("создание папки на консоли", (SD / "Новая папка UI").is_dir())
    remote = app.window.files_page.remote
    remote.run_fs(lambda: remote.fs_rename("/1: SD Card/Новая папка UI", "/1: SD Card/Папка 2"),
                  lambda _r: remote.refresh())


@step(1200)
def t_upload():
    check("переименование на консоли", (SD / "Папка 2").is_dir() and not (SD / "Новая папка UI").exists())
    src = WORK / "Пакет файлов"
    (src / "вложенная").mkdir(parents=True)
    (src / "a.txt").write_text("привет")
    (src / "вложенная" / "b.bin").write_bytes(os.urandom(3 * 1024 * 1024))
    app.window.files_page._upload_paths([str(src)], "/1: SD Card/Папка 2")  # noqa: SLF001


@step(3000)
def t_download():
    up = SD / "Папка 2" / "Пакет файлов"
    check("рекурсивная загрузка папки на консоль",
          (up / "вложенная" / "b.bin").stat().st_size == 3 * 1024 * 1024 if (up / "вложенная" / "b.bin").exists() else False)
    from nxdock.core.transfers import Source
    app.window.files_page._download_sources(  # noqa: SLF001
        [Source("/1: SD Card/Папка 2", True)], str(WORK / "dl"))


@step(3000)
def t_delete():
    got = WORK / "dl" / "Папка 2" / "Пакет файлов" / "a.txt"
    check("рекурсивное скачивание на ПК", got.exists() and got.read_text() == "привет")
    remote = app.window.files_page.remote
    remote.run_fs(lambda: remote.client.delete("/1: SD Card/Папка 2", True), lambda _r: None)


# ---------------------------------------------------------------- моды
@step(1500)
def t_mod_install():
    check("рекурсивное удаление на консоли", not (SD / "Папка 2").exists())
    app.window.show_page("mods")
    mod = WORK / "MyZeldaMod" / "romfs" / "Pack"
    mod.mkdir(parents=True)
    (mod / "new_file.pack").write_bytes(b"MOD" * 1000)
    pkg = analyze_package(str(WORK / "MyZeldaMod"))
    check("распознавание мода без Title ID", pkg.kind == PackageKind.TITLE)
    acts = app.window.mods_page.actions
    acts.existing_tids = {"01007EF00011E000"}
    acts._do_install(pkg, "01007EF00011E000", backup=["01007EF00011E000"])  # noqa: SLF001


@step(3500)
def t_mod_check():
    tid = "01007EF00011E000"
    installed = SD / "atmosphere" / "contents" / tid / "romfs" / "Pack" / "new_file.pack"
    check("установка мода в contents/<TID>", installed.exists())
    backups = app.window.mods_page.actions.backups(tid)
    ok = bool(backups) and (backups[0] / "cheats").is_dir() and not (backups[0] / "romfs" / "Pack").exists()
    check("бэкап до установки (без новых файлов)", ok, str(backups[0]) if backups else "нет копий")
    # 5 игр с модами + 1 отключённый мод (contents_disabled)
    check("сетка модов обновлена", len(app.window.mods_page.titles) == 6)
    # Восстановление: удаляем текущие файлы и заливаем копию.
    acts = app.window.mods_page.actions
    items = [str(p) for p in sorted(backups[0].iterdir())]
    app.ctx.session.run(lambda c: c.delete_recursive(acts.title_path(tid)),
                        lambda _r: app.ctx.transfers.upload(items, acts.title_path(tid)))


@step(3000)
def t_mod_restored():
    tdir = SD / "atmosphere" / "contents" / "01007EF00011E000"
    check("восстановление мода из копии",
          (tdir / "cheats").is_dir() and not (tdir / "romfs" / "Pack" / "new_file.pack").exists())
    # ZIP со структурой SD-карты
    z = WORK / "zipmod"
    (z / "atmosphere" / "contents" / "0100152000022000" / "romfs").mkdir(parents=True)
    (z / "atmosphere" / "contents" / "0100152000022000" / "romfs" / "kart.bin").write_bytes(b"k")
    shutil.make_archive(str(WORK / "kart"), "zip", str(z))
    pkg = analyze_package(str(WORK / "kart.zip"))
    check("ZIP-мод со структурой SD", pkg.kind == PackageKind.SD_ROOT and pkg.title_ids == ["0100152000022000"])
    app.window.mods_page.actions._do_install(pkg, None, backup=[])  # noqa: SLF001


@step(2500)
def t_zip_check():
    f = SD / "atmosphere" / "contents" / "0100152000022000" / "romfs" / "kart.bin"
    check("установка ZIP-мода", f.exists())
    app.window.show_page("saves")


# ---------------------------------------------------------------- сохранения
@step(2000)
def t_saves():
    page = app.window.saves_page
    page.reload()


@step(1500)
def t_saves_backup():
    page = app.window.saves_page
    from nxdock.core.saves import detect_sources, list_games
    client = app.ctx.session.client
    games = [g for s in detect_sources(client, app.ctx.session.sd_root)
             for g in list_games(client, s, app.ctx.name_of)]
    check("найдены сохранения", len(games) == 2, ", ".join(g.name for g in games))
    self_game = next(g for g in games if g.title_id)
    page.backup(self_game)
    t_saves_backup.game = self_game


@step(2000)
def t_saves_check():
    page = app.window.saves_page
    gdir = page.root / "The Legend of Zelda_ Breath of the Wild"
    backups = [p for p in gdir.iterdir() if p.is_dir()] if gdir.exists() else []
    metas = list(gdir.glob("*.backup.json")) if gdir.exists() else []
    check("бэкап сохранения на ПК", bool(backups) and (backups[0] / "0" / "option.sav").exists(),
          str(gdir))
    check("метаданные бэкапа", bool(metas))
    # Портим сохранение на «консоли» и восстанавливаем.
    sav = FTP_ROOT / "7: Saves" / "01007EF00011E000 [Zelda BotW]" / "0" / "option.sav"
    original = (backups[0] / "0" / "option.sav").read_bytes()
    sav.write_bytes(b"broken")
    meta = json.loads(metas[0].read_text(encoding="utf-8"))
    # Восстановление с подтверждением: окно подтверждаем сразу.
    import nxdock.ui.saves_page as saves_mod
    orig_confirm = saves_mod.confirm
    saves_mod.confirm = lambda _parent, _title, _body, _label, callback, **_kw: callback()
    try:
        page._restore(backups[0], meta["remote_path"], "test")  # noqa: SLF001
    finally:
        saves_mod.confirm = orig_confirm
    t_saves_check.original = original
    t_saves_check.sav = sav


@step(2000)
def t_saves_restored():
    check("восстановление сохранения", t_saves_check.sav.read_bytes() == t_saves_check.original)
    page = app.window.saves_page
    page._render()  # noqa: SLF001
    copies = [b for e in page._entries() for b, _m in e.backups]  # noqa: SLF001
    check("список копий на ПК", bool(copies) and page.list.get_first_child() is not None,
          str(copies))


# ---------------------------------------------------------------- обрыв связи
@step(200)
def t_reconnect():
    # Имитируем обрыв: закрываем сокет основного соединения.
    client = app.ctx.session.client
    client._ftp.sock.close()  # noqa: SLF001
    app.ctx.session.run(lambda c: c.list_dir("/"), lambda r: setattr(t_reconnect, "ok", bool(r)),
                        lambda e: setattr(t_reconnect, "err", str(e)))


@step(2500)
def t_reconnect_check():
    check("автовосстановление соединения после обрыва", getattr(t_reconnect, "ok", False),
          getattr(t_reconnect, "err", ""))
    check("сессия в состоянии «подключено»", app.ctx.session.is_connected)


@step(100)
def t_quit():
    app.quit()


def run(i: int = 0) -> None:
    if i >= len(steps):
        return
    delay, fn = steps[i]

    def fire() -> bool:
        try:
            fn()
        except Exception:  # noqa: BLE001
            check(fn.__name__, False, traceback.format_exc())
        run(i + 1)
        return False

    GLib.timeout_add(delay, fire)


def on_activate(_a):
    GLib.idle_add(lambda: (Gtk.Settings.get_default().set_property("gtk-enable-animations", False),
                           run(), False)[-1])


app.connect("activate", on_activate)
app.run([sys.argv[0]])
failed = [r for r in results if not r[1]]
print(f"\nИТОГО: {len(results) - len(failed)}/{len(results)} проверок пройдено")
sys.exit(1 if failed else 0)
