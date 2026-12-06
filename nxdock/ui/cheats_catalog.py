"""Диалог «Читы из базы»: выбор версии игры и читов из switch-cheats-db."""

from __future__ import annotations

from typing import Callable

from gi.repository import Adw, GLib, Gtk

from ..core import cheats, cheats_db
from ..core.cheats_db import DbBuild, GameCheats
from ..core.ftp_client import FtpClient, friendly_error
from ..core.paths import rjoin
from ..core.tasks import run_async
from .context import AppContext
from .widgets import GameCover, button, label, tag


class CheatsCatalog(Adw.Dialog):
    def __init__(self, ctx: AppContext, title_id: str, cheats_dir: str,
                 on_installed: Callable[[], None]):
        super().__init__(title="Читы из базы", content_width=600, content_height=680)
        self.ctx = ctx
        self.tid = title_id.upper()
        self.cheats_dir = cheats_dir
        self.on_installed = on_installed
        self.game: GameCheats | None = None
        self.on_console: dict[str, set[str]] = {}  # Build ID → названия читов на консоли
        self._checks: list[tuple[cheats_db.DbCheat, Gtk.CheckButton]] = []

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(18)

        name = ctx.name_of(self.tid) or self.tid
        head = Gtk.Box(spacing=12)
        head.append(GameCover(ctx, self.tid, name, 44, 44, "nx-cover-round"))
        t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        t.append(label(name, ("heading",), ellipsize=True))
        t.append(label(self.tid, ("nx-game-id",)))
        head.append(t)
        box.append(head)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        sp = Adw.Spinner()
        sp.set_size_request(32, 32)
        self.stack.add_named(sp, "loading")
        self.status = Adw.StatusPage(icon_name="input-gaming-symbolic")
        self.status.add_css_class("compact")
        self.stack.add_named(self.status, "status")
        self.stack.add_named(self._build_main(), "main")
        box.append(self.stack)

        box.append(label("Читы из switch-cheats-db (GBAtemp)", ("nx-dim", "caption"),
                         wrap=True))
        tv.set_content(box)

        bottom = Gtk.Box(halign=Gtk.Align.END)
        for side in ("bottom", "start", "end"):
            getattr(bottom, f"set_margin_{side}")(18)
        self.install_btn = button("Установить", "folder-download-symbolic",
                                  ("suggested-action", "pill"), on_click=lambda _b: self._install())
        bottom.append(self.install_btn)
        tv.add_bottom_bar(bottom)
        self.set_child(tv)
        self._load()

    def _build_main(self) -> Gtk.Widget:
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        group = Adw.PreferencesGroup()
        self.version_row = Adw.ComboRow(title="Версия игры",
                                        subtitle="Видна в DBI")
        self.version_row.connect("notify::selected", lambda *_a: self._fill_cheats())
        group.add(self.version_row)
        main.append(group)

        self.warning = label("", ("nx-dim",), wrap=True)
        self.warning.add_css_class("warning")
        main.append(self.warning)

        bar = Gtk.Box(spacing=8)
        self.count = label("", ("nx-dim",))
        self.count.set_hexpand(True)
        bar.append(self.count)
        self.all_btn = button("Выбрать все", css=("flat",), on_click=lambda _b: self._set_all(True))
        self.none_btn = button("Снять все", css=("flat",), on_click=lambda _b: self._set_all(False))
        bar.append(self.all_btn)
        bar.append(self.none_btn)
        main.append(bar)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        self.list.add_css_class("boxed-list")
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.list)
        main.append(sw)
        return main

    # ------------------------------------------------------------ загрузка
    def _load(self) -> None:
        self.stack.set_visible_child_name("loading")
        self.install_btn.set_sensitive(False)
        path = self.cheats_dir

        def read_console(c: FtpClient) -> dict[str, set[str]]:
            try:
                entries = c.list_dir(path)
            except Exception as exc:  # noqa: BLE001
                if "550" in str(exc):
                    return {}
                raise
            found: dict[str, set[str]] = {}
            for e in entries:
                if e.is_dir or not e.name.lower().endswith(".txt") \
                        or e.name.lower() == cheats.TOGGLES_FILE:
                    continue
                text = cheats.decode(c.read_bytes(e.path, 1024 * 1024))
                found[e.name[:-4].upper()] = {x.name for x in cheats.parse_cheats(text)}
            return found

        def got_console(found: dict[str, set[str]]) -> None:
            self.on_console = found
            run_async(lambda: cheats_db.fetch(self.tid), self._loaded, self._failed)

        self.ctx.session.run(read_console, got_console, self._failed)

    def _failed(self, exc: BaseException) -> None:
        self.status.set_title("Не удалось загрузить читы")
        self.status.set_description(friendly_error(exc))
        self.stack.set_visible_child_name("status")

    def _loaded(self, game: GameCheats) -> None:
        self.game = game
        if not game.builds:
            self.status.set_title("В базе нет читов для этой игры")
            self.status.set_description("")
            self.stack.set_visible_child_name("status")
            return
        labels = [cheats_db.version_label(b.versions, game.latest)
                  + (" · на консоли" if b.build_id in self.on_console else "")
                  for b in game.builds]
        self.version_row.set_model(Gtk.StringList.new(labels))
        self.version_row.set_selected(self._default_index(game))
        if game.latest is not None and not any(game.latest in b.versions for b in game.builds):
            self.warning.set_text(f"Для v{game.latest} читов пока нет, "
                                  "а от других версий не подойдут.")
            self.warning.set_visible(True)
        else:
            self.warning.set_visible(False)
        self.stack.set_visible_child_name("main")
        self._fill_cheats()

    def _default_index(self, game: GameCheats) -> int:
        """Версия, читы которой уже на консоли; иначе последняя; иначе самая новая."""
        for i, b in enumerate(game.builds):
            if b.build_id in self.on_console:
                return i
        for i, b in enumerate(game.builds):
            if game.latest in b.versions:
                return i
        return 0

    # ------------------------------------------------------------ список
    @property
    def build(self) -> DbBuild | None:
        if self.game is None or not self.game.builds:
            return None
        i = self.version_row.get_selected()
        return self.game.builds[i] if 0 <= i < len(self.game.builds) else None

    def _fill_cheats(self) -> None:
        self.list.remove_all()
        self._checks.clear()
        b = self.build
        if b is None:
            return
        have = self.on_console.get(b.build_id, set())
        for c in b.cheats:
            row = Adw.ActionRow(title=GLib.markup_escape_text(c.name))
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            row.add_prefix(check)
            if c.name in have:
                check.set_active(True)
                check.set_sensitive(False)
                row.set_subtitle("Уже на консоли")
            elif c.master:
                # Мастер-код нужен остальным читам — ставится всегда.
                check.set_active(True)
                check.set_sensitive(False)
                row.add_suffix(tag("Мастер-код", "yellow"))
            else:
                row.set_activatable_widget(check)
                check.connect("toggled", lambda *_a: self._sync())
                self._checks.append((c, check))
            if c.gfx:
                row.add_suffix(tag("Графика"))
            self.list.append(row)
        self._sync()

    def _selected(self) -> list[cheats_db.DbCheat]:
        b = self.build
        if b is None:
            return []
        have = self.on_console.get(b.build_id, set())
        picked = {id(c) for c, chk in self._checks if chk.get_active()}
        return [c for c in b.cheats
                if c.name not in have and (id(c) in picked or c.master)]

    def _sync(self) -> None:
        b = self.build
        total = len(b.cheats) if b else 0
        n = sum(1 for _c, chk in self._checks if chk.get_active())
        self.count.set_text(f"Выбрано {n} из {len(self._checks)}" if self._checks
                            else f"Все {total} читов уже на консоли")
        self.all_btn.set_visible(len(self._checks) > 1)
        self.none_btn.set_visible(len(self._checks) > 1)
        self.install_btn.set_sensitive(n > 0)
        self.install_btn.get_child().set_label(f"Установить {n}" if n else "Установить")

    def _set_all(self, value: bool) -> None:
        for _c, chk in self._checks:
            chk.set_active(value)

    # ------------------------------------------------------------ установка
    def _install(self) -> None:
        b = self.build
        chosen = self._selected()
        if b is None or not chosen:
            return
        base = self.cheats_dir
        target = rjoin(base, f"{b.build_id}.txt")
        self.install_btn.set_sensitive(False)

        def work(c: FtpClient) -> int:
            c.makedirs(base)
            try:
                existing = cheats.decode(c.read_bytes(target, 1024 * 1024))
            except Exception as exc:  # noqa: BLE001
                if "550" not in str(exc):
                    raise
                existing = ""
            text, added = cheats_db.merge(existing, chosen)
            c.write_bytes(target, text.encode("utf-8"))
            return added

        def done(added: int) -> None:
            self.ctx.toast(f"Добавлено читов: {added}")
            self.close()
            self.on_installed()

        def fail(exc: BaseException) -> None:
            self.install_btn.set_sensitive(True)
            self.ctx.toast(f"Не удалось установить читы: {friendly_error(exc)}", 6)

        self.ctx.session.run(work, done, fail)
