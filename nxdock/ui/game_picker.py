"""Диалог выбора игры по названию или Title ID."""

from __future__ import annotations

from typing import Callable

from gi.repository import Adw, Gtk

from ..core.paths import plural
from ..core.titledb import TitleInfo, is_title_id
from .context import AppContext
from .widgets import GameCover, label


class _Row(Gtk.ListBoxRow):
    def __init__(self, tid: str):
        super().__init__(activatable=True)
        self.tid = tid


class GamePicker(Adw.Dialog):
    def __init__(self, ctx: AppContext, on_pick: Callable[[str], None], heading: str,
                 description: str = "", preset: list[TitleInfo] | None = None):
        super().__init__(title=heading, content_width=520, content_height=600)
        self.ctx = ctx
        self.on_pick = on_pick

        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        tv.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(18)
        if description:
            box.append(label(description, ("nx-dim",), wrap=True))
        self.search = Gtk.SearchEntry(placeholder_text="Название игры или Title ID (16 символов)")
        self.search.add_css_class("nx-search")
        self.search.connect("search-changed", lambda *_a: self._update())
        self.search.connect("activate", lambda *_a: self._activate_first())
        box.append(self.search)

        self.manual = Gtk.Button()
        self.manual.add_css_class("nx-soft")
        self.manual.connect("clicked", lambda _b: self._pick(self.search.get_text().strip().upper()))
        self.manual.set_visible(False)
        box.append(self.manual)

        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class("boxed-list")
        self.list.connect("row-activated", lambda _l, row: self._pick(row.tid))
        sw = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        sw.set_child(self.list)
        box.append(sw)

        self.hint = Adw.StatusPage(icon_name="edit-find-symbolic", title="Найдите игру",
                                   description=f"В локальной базе {plural(len(ctx.titledb), 'игра', 'игры', 'игр')}")
        self.hint.add_css_class("compact")
        box.append(self.hint)
        tv.set_content(box)
        self.set_child(tv)
        self._preset = preset or []
        self._update()

    def _update(self) -> None:
        q = self.search.get_text().strip()
        while (row := self.list.get_row_at_index(0)) is not None:
            self.list.remove(row)
        results = self.ctx.titledb.search(q, 40) if q else self._preset
        self.manual.set_visible(is_title_id(q))
        if is_title_id(q):
            name = self.ctx.name_of(q.upper())
            text = f"Использовать Title ID {q.upper()}" + (f" — {name}" if name else "")
            self.manual.set_label(text)
        for info in results:
            row = _Row(info.title_id)
            inner = Gtk.Box(spacing=12)
            for side in ("top", "bottom", "start", "end"):
                getattr(inner, f"set_margin_{side}")(8)
            inner.append(GameCover(self.ctx, info.title_id, info.name, 44, 44, "nx-cover-round"))
            t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
            t.append(label(info.name, ("heading",), ellipsize=True))
            t.append(label(info.title_id, ("nx-game-id",)))
            inner.append(t)
            row.set_child(inner)
            self.list.append(row)
        has = bool(results)
        self.list.set_visible(has)
        self.list.get_parent().get_parent().set_visible(has)
        self.hint.set_visible(not has)
        if q and not has and not is_title_id(q):
            self.hint.set_title("Ничего не найдено")
            self.hint.set_description("Попробуйте английское название или введите Title ID вручную")
        elif not q:
            self.hint.set_title("Найдите игру")

    def _activate_first(self) -> None:
        q = self.search.get_text().strip()
        if is_title_id(q):
            self._pick(q.upper())
            return
        row = self.list.get_row_at_index(0)
        if row is not None:
            self._pick(row.tid)

    def _pick(self, tid: str) -> None:
        if not is_title_id(tid):
            return
        self.close()
        self.on_pick(tid.upper())
