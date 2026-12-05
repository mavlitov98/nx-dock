"""Новые разделы через объекты интерфейса: моды вкл/выкл, читы, бэкап SD, место на SD,
homebrew и обновление Ultra NX с откатом. Диалоги подтверждения обходятся прямыми вызовами.

    PYTHONPATH=<pyftpdlib> python3 tests/fake_switch_server.py /tmp/fake 2131 &
    GDK_BACKEND=broadway BROADWAY_DISPLAY=:7 XDG_CONFIG_HOME=/tmp/c XDG_CACHE_HOME=/tmp/k \\
      SM_PORT=2131 SM_FTP_ROOT=/tmp/fake python3 tests/ui_features.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

PORT = int(os.environ.get("SM_PORT", "2131"))
FTP_ROOT = Path(os.environ["SM_FTP_ROOT"])
SD = FTP_ROOT / "1: SD Card"
BACKUP = Path(tempfile.mkdtemp(prefix="nxd-ui-bk-"))

cfg = Path(os.environ["XDG_CONFIG_HOME"]) / "nxdock"
cfg.mkdir(parents=True, exist_ok=True)
(cfg / "settings.json").write_text(json.dumps({
    "host": "127.0.0.1", "port": PORT, "auto_connect": True, "backup_dir": str(BACKUP),
    "download_covers": False, "sd_backup_folders": ["atmosphere", "switch", "config"]}))

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from fake_switch_server import make_nro  # noqa: E402
from nxdock.app import NXDockApp  # noqa: E402
from nxdock.core import sd_backup, ultranx  # noqa: E402
from nxdock.core.github import Asset, Release  # noqa: E402

# Тест без сети: GitHub подменяется локальными релизами.
import nxdock.core.github as _gh  # noqa: E402

FAKE_RELEASES: dict[str, Release] = {}


def _fake_latest(repo: str, max_age: int = 0) -> Release:
    if repo in FAKE_RELEASES:
        return FAKE_RELEASES[repo]
    return Release(repo, "v1.0.0", "1.0.0", "", "", "https://example.invalid", [])


_gh.latest_release = _fake_latest
ultranx.latest_release = _fake_latest
FAKE_RELEASES["rashevskyv/dbi"] = Release("rashevskyv/dbi", "912ru", "912ru", "", "", "",
                                          [Asset("DBI.nro", "file:///nonexistent", 1)])

app = NXDockApp()
app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
results: list[tuple[str, bool]] = []
steps: list = []
ZELDA = "01007EF00011E000"


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


def step(delay: int):
    def deco(fn):
        steps.append((delay, fn))
        return fn
    return deco


def w():
    return app.window


# ---------------------------------------------------------------- моды
@step(2500)
def t_mods_open():
    check("подключено", app.ctx.session.sd_ready)
    w().show_page("mods")


@step(2000)
def t_mods_toggle():
    mp = w().mods_page
    titles = {t.title_id: t for t in mp.titles}
    check("моды: отключённый мод показан", "0100ABF008968000" in titles
          and not titles["0100ABF008968000"].enabled)
    cards = [c for c in iter_children(mp.flow)]
    check("моды: у карточек есть переключатели",
          sum(1 for c in cards if find(c, Gtk.Switch)) == sum(1 for t in mp.titles if t.has_toggle))
    mp.actions.set_enabled(ZELDA, False)


@step(1500)
def t_mods_toggled():
    check("моды: выключение с карточки", (SD / "atmosphere/contents_disabled" / ZELDA / "romfs").is_dir()
          and (SD / "atmosphere/contents" / ZELDA / "cheats").is_dir())
    mp = w().mods_page
    t = next(t for t in mp.titles if t.title_id == ZELDA)
    check("моды: список перечитан", not t.enabled)
    mp.open_title(t)


@step(1500)
def t_detail():
    page = w().mods_page.nav.get_visible_page()
    check("страница игры: переключатель «отключён»", not page.toggle.get_active()
          and page.toggle_box.get_visible())
    check("страница игры: файлы из contents_disabled", "contents_disabled" in page.pane.path,
          page.pane.path)
    page.toggle.set_active(True)


@step(1500)
def t_detail_enabled():
    page = w().mods_page.nav.get_visible_page()
    check("страница игры: мод включён переключателем",
          (SD / "atmosphere/contents" / ZELDA / "romfs").is_dir()
          and not (SD / "atmosphere/contents_disabled" / ZELDA).exists())
    check("страница игры: панель вернулась в contents", page.pane.path.endswith(f"contents/{ZELDA}"),
          page.pane.path)
    page.views.set_visible_child_name("cheats")


@step(1500)
def t_cheats():
    page = w().mods_page.nav.get_visible_page()
    cv = page.cheats
    names = [n for n, _r in cv._switches]  # noqa: SLF001
    check("читы: обычные читы с переключателями", names ==
          ["Infinite Hearts", "Moon Jump", "Max Rupees"], str(names))
    dict(cv._switches)["Moon Jump"].set_active(False)  # noqa: SLF001


@step(1500)
def t_cheats_saved():
    toggles = SD / "atmosphere/contents" / ZELDA / "cheats/toggles.txt"
    text = toggles.read_text() if toggles.exists() else ""
    check("читы: toggles.txt записан на консоль", "[Moon Jump]\nfalse" in text
          and "[Infinite Hearts]\ntrue" in text, repr(text))
    page = w().mods_page.nav.get_visible_page()
    page.cheats._upload("[New Cheat]\n04000000 0 1\n", "1122334455667788", lambda: None)  # noqa


@step(1500)
def t_cheats_import():
    f = SD / "atmosphere/contents" / ZELDA / "cheats/1122334455667788.txt"
    page = w().mods_page.nav.get_visible_page()
    check("читы: импорт файла с Build ID", f.exists() and len(page.cheats.files) == 2)
    w().mods_page.nav.pop()


# ---------------------------------------------------------------- бэкап SD
@step(300)
def t_backup():
    w().show_page("backup")


@step(1200)
def t_backup_start():
    bp = w().backup_page
    check("бэкап: папки из настроек отмечены",
          sorted(bp._selected()) == ["atmosphere", "config", "switch"], str(bp._selected()))  # noqa
    bp._start()  # noqa: SLF001


@step(3000)
def t_backup_done():
    snaps = sd_backup.list_snapshots(BACKUP)
    check("бэкап: копия создана из интерфейса", len(snaps) == 1
          and (snaps[0].files_dir / "switch/DBI/DBI.nro").exists())
    rows = list(iter_children(w().backup_page.snap_list))
    check("бэкап: копия в списке", len(rows) == 1)


# ---------------------------------------------------------------- место
@step(300)
def t_space():
    w().show_page("space")
    w().space_page._toggle_scan()  # noqa: SLF001


@step(2500)
def t_space_done():
    sp = w().space_page
    total = sum(p.stat().st_size for p in SD.rglob("*") if p.is_file())
    check("место: анализ завершён", sp.tree is not None and sp.tree.size == total,
          f"{sp.tree.size if sp.tree else None} vs {total}")
    check("место: диаграмма заполнена", len(sp.bar.parts) >= 3)
    rows = list(iter_children(sp.folder_list))
    check("место: список папок", len(rows) >= 5)


# ---------------------------------------------------------------- homebrew
@step(300)
def t_hb():
    w().show_page("homebrew")


@step(2500)
def t_hb_list():
    hp = w().homebrew_page
    names = sorted(r.app.display_name for r in hp.rows.values())
    check("homebrew: приложения с именами из NACP", names ==
          ["DBI", "JKSV", "My Tool", "Ultrahand"], str(names))
    row = next(r for r in hp.rows.values() if r.app.filename == "DBI.nro")
    check("homebrew: найдено обновление DBI", row.update_btn.get_visible()
          and row.update_btn.get_tooltip_text() == "Обновить до 912ru")
    jksv = next(r for r in hp.rows.values() if r.app.filename == "JKSV.nro")
    check("homebrew: без файла в релизе кнопки нет", not jksv.update_btn.get_visible())
    new = Path(tempfile.mkdtemp()) / "DBI.nro"
    new.write_bytes(make_nro("DBI", "rashevskyv", "912", None))
    t_hb_list.new = new
    hp._upload_update(row, new, "912")  # noqa: SLF001


@step(2500)
def t_hb_updated():
    data = (SD / "switch/DBI/DBI.nro").read_bytes()
    check("homebrew: обновление записано", data == t_hb_list.new.read_bytes())
    backups = list((BACKUP / "Homebrew" / "DBI.nro").glob("*/DBI.nro"))
    check("homebrew: старая версия сохранена на ПК", len(backups) == 1)
    hp = w().homebrew_page
    row = next((r for r in hp.rows.values() if r.app.filename == "DBI.nro"), None)
    check("homebrew: версия перечитана", row is not None and row.app.info.version == "912",
          row.app.info.version if row else "")


# ---------------------------------------------------------------- Ultra NX
@step(300)
def t_unx():
    rel_dir = Path(tempfile.mkdtemp(prefix="nxd-rel-"))
    z = rel_dir / "Ultra.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("UltraNX/atmosphere/package3", b"NEW-PACKAGE3")
        zf.writestr("UltraNX/bootloader/hekate_ipl.ini", "[config]\n")
        zf.writestr("UltraNX/config/aio-switch-updater/custom_packs.json",
                    '{"ams": {"[PACK] UltraNX 3.1|R3": "x"}}')
        zf.writestr("UltraNX/config/aio-switch-updater/preserve.txt", "/bootloader/hekate_ipl.ini")
        zf.writestr("UltraNX/switch/NewApp/new.nro", make_nro("New", "a", "1"))
    rel = Release("Ultra-NX/UltraNX", "3.1-R3", "UltraNX 3.1|R3", "2026-11-11T18:42:38Z",
                  "### RU:\nПолная поддержка HOS 23.5.0\n### EN:\nx", "",
                  [Asset("Ultra.zip", z.as_uri(), z.stat().st_size,
                         hashlib.sha256(z.read_bytes()).hexdigest())])
    page = w().ultranx_page
    t_unx.before = {p: p.read_bytes() for p in SD.rglob("*") if p.is_file() and p.name != "big.bin"}
    FAKE_RELEASES[ultranx.REPO] = rel
    w().show_page("ultranx")


@step(1200)
def t_unx_state():
    page = w().ultranx_page
    check("Ultra NX: установленная версия прочитана с SD", page.installed == "3.1|R2")
    check("Ultra NX: кнопка «Обновить»",
          page.update_btn.get_child().get_label() == "Обновить"
          and page.update_btn.get_sensitive())
    page._run_update()  # noqa: SLF001 — подтверждение пропускаем


@step(5000)
def t_unx_done():
    page = w().ultranx_page
    print("  шаги:", [(k, r.sub.get_text(), r.icon.get_css_classes()) for k, r in page.steps.items()])
    dlg = w().get_visible_dialog()
    if dlg is not None:
        print("  диалог:", dlg.get_heading(), "|", dlg.get_body())
    check("Ultra NX: обновление установлено", (SD / "atmosphere/package3").read_bytes()
          == b"NEW-PACKAGE3" and page.installed == "3.1|R3")
    check("Ultra NX: настройки hekate не тронуты",
          "мои настройки" in (SD / "bootloader/hekate_ipl.ini").read_text())
    check("Ultra NX: все шаги отмечены", all("sm-step-done" in r.icon.get_css_classes()
                                             for r in page.steps.values()))
    backups = ultranx.list_backups(BACKUP)
    check("Ultra NX: копия в истории", len(backups) == 1 and backups[0].status == "installed")
    close_dialogs()
    page._rollback(backups[0], ask=False)  # noqa: SLF001


@step(3000)
def t_unx_rollback():
    after = {p: p.read_bytes() for p in SD.rglob("*") if p.is_file() and p.name != "big.bin"}
    check("Ultra NX: откат из интерфейса вернул SD", after == t_unx.before
          and not (SD / "switch/NewApp").exists(),
          f"лишние {[str(p) for p in set(after) - set(t_unx.before)]}")
    check("Ultra NX: после отката снова 3.1|R2", w().ultranx_page.installed == "3.1|R2")
    close_dialogs()


@step(200)
def t_quit():
    app.quit()


# ---------------------------------------------------------------- утилиты
def iter_children(widget):
    c = widget.get_first_child()
    while c is not None:
        yield c
        c = c.get_next_sibling()


def find(widget, cls):
    if isinstance(widget, cls):
        return widget
    for c in iter_children(widget):
        r = find(c, cls)
        if r is not None:
            return r
    return None


def close_dialogs():
    dlg = w().get_visible_dialog()
    while dlg is not None:
        dlg.force_close()
        dlg = w().get_visible_dialog()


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
