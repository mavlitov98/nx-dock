"""Панель файлового менеджера: локальная (ПК) и удалённая (Switch)."""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from ..core.ftp_client import FtpClient, friendly_error
from ..core.paths import human_size, rjoin, rname, rnorm, rparent
from ..core.tasks import run_async
from ..core.transfers import Source
from .context import AppContext
from .widgets import button, confirm, disconnected_status, icon_bubble, label, prompt_text, \
    validate_filename

REMOTE_DND_PREFIX = "nxdock-remote\n"

ARCHIVE_EXT = {".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"}
GAME_EXT = {".nsp", ".xci", ".nsz", ".xcz", ".nro", ".nca"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".avi"}
AUDIO_EXT = {".mp3", ".ogg", ".wav", ".flac", ".bfstm"}
TEXT_EXT = {".txt", ".ini", ".json", ".cfg", ".log", ".md", ".xml", ".toml", ".yaml", ".yml"}


def icon_for(name: str, is_dir: bool) -> tuple[str, str]:
    if is_dir:
        return "folder-symbolic", "folder"
    ext = os.path.splitext(name)[1].lower()
    if ext in GAME_EXT:
        return "input-gaming-symbolic", "game"
    if ext in ARCHIVE_EXT:
        return "package-x-generic-symbolic", "archive"
    if ext in IMAGE_EXT:
        return "image-x-generic-symbolic", "file"
    if ext in VIDEO_EXT:
        return "video-x-generic-symbolic", "file"
    if ext in AUDIO_EXT:
        return "audio-x-generic-symbolic", "file"
    if ext in TEXT_EXT:
        return "x-office-document-symbolic", "file"
    return "text-x-generic-symbolic", "file"


class FileItem(GObject.Object):
    def __init__(self, name: str, path: str, is_dir: bool, size: int = 0,
                 mtime: float | None = None, display: str | None = None):
        super().__init__()
        self.name = name
        self.path = path
        self.is_dir = is_dir
        self.size = size
        self.mtime = mtime
        self.display = display or name


class _Cell(Gtk.Box):
    """Ячейка таблицы, помнящая позицию строки (для контекстного меню и DnD)."""

    def __init__(self) -> None:
        super().__init__(spacing=10)
        self.position = -1
        self.item: FileItem | None = None


# Глобально: какая панель начала текущее перетаскивание (чтобы игнорировать drop на себя).
_drag_origin: "FilePane | None" = None


class FilePane(Gtk.Box):
    """Базовая панель. Наследники реализуют операции с файловой системой."""

    is_remote = False

    def __init__(self, ctx: AppContext, title: str, subtitle: str, icon: str, icon_color: str = ""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.add_css_class("sm-pane")
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.path = ""
        self.home = ""
        self.history: list[str] = []
        self.show_hidden = False
        self._load_token = 0
        self.on_transfer: Callable[[list[FileItem]], None] | None = None
        self.on_drop_paths: Callable[[list[str], str], None] | None = None
        self.on_drop_remote: Callable[[list[Source], str], None] | None = None
        self.on_path_changed: Callable[[str], None] | None = None

        self._build_header(title, subtitle, icon, icon_color)
        self._build_view()
        self._build_footer()
        self._install_actions()
        self._install_shortcuts()
        self._install_dnd()

    # ================================================================ построение UI
    def _build_header(self, title: str, subtitle: str, icon: str, color: str) -> None:
        header = Gtk.Box(spacing=12)
        header.add_css_class("sm-pane-header")
        header.append(icon_bubble(icon, color))
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        titles.append(label(title, ("sm-pane-title",), ellipsize=True))
        self.subtitle_label = label(subtitle, ("sm-dim", "caption"), ellipsize=True)
        self.subtitle_label.set_max_width_chars(28)
        titles.append(self.subtitle_label)
        header.append(titles)

        self.header_actions = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        self.header_actions.append(button(icon="folder-new-symbolic", css=("flat",),
                                          tooltip="Новая папка (Ctrl+Shift+N)",
                                          on_click=lambda _b: self.action_new_folder()))
        self.header_actions.append(button(icon="view-refresh-symbolic", css=("flat",),
                                          tooltip="Обновить (Ctrl+R)",
                                          on_click=lambda _b: self.refresh()))
        header.append(self.header_actions)
        self.append(header)

        nav = Gtk.Box(spacing=4)
        nav.set_margin_start(12)
        nav.set_margin_end(12)
        nav.set_margin_bottom(8)
        self.back_btn = button(icon="go-previous-symbolic", css=("flat", "circular"), tooltip="Назад",
                               on_click=lambda _b: self.go_back())
        self.up_btn = button(icon="go-up-symbolic", css=("flat", "circular"),
                             tooltip="Вверх (Backspace)", on_click=lambda _b: self.go_up())
        self.home_btn = button(icon="go-home-symbolic", css=("flat", "circular"),
                               tooltip="Домой", on_click=lambda _b: self.navigate(self.home))
        self.path_entry = Gtk.Entry(hexpand=True, width_chars=8)
        self.path_entry.add_css_class("sm-path-entry")
        self.path_entry.connect("activate", lambda e: self.navigate(e.get_text()))
        for w in (self.back_btn, self.up_btn, self.home_btn, self.path_entry):
            nav.append(w)
        self.append(nav)

    def _build_view(self) -> None:
        self.store = Gio.ListStore(item_type=FileItem)
        self.filter = Gtk.CustomFilter.new(self._filter_func, None)
        filtered = Gtk.FilterListModel(model=self.store, filter=self.filter)

        self.view = Gtk.ColumnView(show_column_separators=False, show_row_separators=False,
                                   reorderable=False)
        self.view.add_css_class("data-table")

        name_col = Gtk.ColumnViewColumn(title="ИМЯ", expand=True, resizable=True,
                                        factory=self._factory(self._setup_name, self._bind_name))
        name_col.set_sorter(Gtk.CustomSorter.new(
            lambda a, b, _d: _cmp(a.name.lower(), b.name.lower()), None))
        size_col = Gtk.ColumnViewColumn(title="РАЗМЕР", resizable=True, fixed_width=88,
                                        factory=self._factory(self._setup_text, self._bind_size))
        size_col.set_sorter(Gtk.CustomSorter.new(lambda a, b, _d: _cmp(a.size, b.size), None))
        date_col = Gtk.ColumnViewColumn(title="ИЗМЕНЁН", resizable=True, fixed_width=124,
                                        factory=self._factory(self._setup_text, self._bind_date))
        date_col.set_sorter(Gtk.CustomSorter.new(
            lambda a, b, _d: _cmp(a.mtime or 0, b.mtime or 0), None))
        for col in (name_col, size_col, date_col):
            self.view.append_column(col)
        self.date_col = date_col

        sorter = Gtk.MultiSorter()
        sorter.append(Gtk.CustomSorter.new(lambda a, b, _d: _cmp(not a.is_dir, not b.is_dir), None))
        sorter.append(self.view.get_sorter())
        self.sorted = Gtk.SortListModel(model=filtered, sorter=sorter)
        self.selection = Gtk.MultiSelection(model=self.sorted)
        self.selection.connect("selection-changed", lambda *_a: self._update_footer())
        self.view.set_model(self.selection)
        self.view.sort_by_column(name_col, Gtk.SortType.ASCENDING)
        self.view.connect("activate", self._on_activate)

        self.scroller = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
        self.scroller.set_child(self.view)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=150, vexpand=True)
        self.stack.add_named(self.scroller, "list")

        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        spinner = Adw.Spinner()
        spinner.set_size_request(40, 40)
        loading.append(spinner)
        loading.append(label("Загрузка…", ("sm-dim",), xalign=0.5))
        self.stack.add_named(loading, "loading")

        self.empty_page = Adw.StatusPage(icon_name="folder-open-symbolic", title="Папка пуста",
                                         description="Перетащите сюда файлы или создайте папку")
        self.empty_page.add_css_class("compact")
        self.stack.add_named(self.empty_page, "empty")

        self.error_page = Adw.StatusPage(icon_name="dialog-error-symbolic", title="Не удалось открыть")
        self.error_page.add_css_class("compact")
        retry = button("Повторить", "view-refresh-symbolic", ("sm-soft", "pill"),
                       on_click=lambda _b: self.refresh())
        retry.set_halign(Gtk.Align.CENTER)
        self.error_page.set_child(retry)
        self.stack.add_named(self.error_page, "error")

        self.append(self.stack)

        # Контекстное меню
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_right_click)
        self.view.add_controller(click)

    def _build_footer(self) -> None:
        self.footer = label("", ("sm-pane-footer",), ellipsize=True)
        self.append(self.footer)

    def _factory(self, setup, bind) -> Gtk.SignalListItemFactory:
        f = Gtk.SignalListItemFactory()
        f.connect("setup", lambda _f, li: setup(li))
        f.connect("bind", lambda _f, li: bind(li))
        return f

    def _setup_name(self, li: Gtk.ListItem) -> None:
        cell = _Cell()
        img = Gtk.Image()
        img.add_css_class("sm-file-icon")
        lbl = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, hexpand=True)
        cell.append(img)
        cell.append(lbl)
        li.set_child(cell)

    def _bind_name(self, li: Gtk.ListItem) -> None:
        cell: _Cell = li.get_child()
        item: FileItem = li.get_item()
        cell.position = li.get_position()
        cell.item = item
        img = cell.get_first_child()
        lbl = img.get_next_sibling()
        icon, kind = icon_for(item.name, item.is_dir)
        img.set_from_icon_name(icon)
        for k in ("folder", "game", "archive", "file"):
            img.remove_css_class(k)
        img.add_css_class(kind)
        lbl.set_text(item.display)
        cell.set_tooltip_text(item.name if item.display == item.name else
                              f"{item.display}\n{item.name}")

    def _setup_text(self, li: Gtk.ListItem) -> None:
        cell = _Cell()
        lbl = Gtk.Label(xalign=0)
        lbl.add_css_class("sm-dim")
        lbl.add_css_class("caption")
        cell.append(lbl)
        li.set_child(cell)

    def _bind_size(self, li: Gtk.ListItem) -> None:
        cell: _Cell = li.get_child()
        item: FileItem = li.get_item()
        cell.position = li.get_position()
        cell.item = item
        cell.get_first_child().set_text("" if item.is_dir else human_size(item.size))

    def _bind_date(self, li: Gtk.ListItem) -> None:
        cell: _Cell = li.get_child()
        item: FileItem = li.get_item()
        cell.position = li.get_position()
        cell.item = item
        # DBI не сообщает время изменения и присылает 1970 год — такие даты не показываем.
        valid = _valid_time(item.mtime)
        text = datetime.fromtimestamp(item.mtime).strftime("%d.%m.%Y %H:%M") if valid else "—"
        cell.get_first_child().set_text(text)

    def _filter_func(self, item: FileItem, _data: object) -> bool:
        return self.show_hidden or not item.name.startswith(".")

    # ================================================================ действия
    def _install_actions(self) -> None:
        group = Gio.SimpleActionGroup()
        self.actions = group
        for name, cb in (
            ("open", lambda *_: self.open_selected()),
            ("transfer", lambda *_: self.request_transfer()),
            ("rename", lambda *_: self.action_rename()),
            ("delete", lambda *_: self.action_delete()),
            ("new-folder", lambda *_: self.action_new_folder()),
            ("refresh", lambda *_: self.refresh()),
            ("copy-path", lambda *_: self.action_copy_path()),
            ("up", lambda *_: self.go_up()),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            group.add_action(act)
        self.insert_action_group("pane", group)

    def _install_shortcuts(self) -> None:
        ctrl = Gtk.ShortcutController(scope=Gtk.ShortcutScope.LOCAL)
        for accel, action in (("Delete", "pane.delete"), ("F2", "pane.rename"),
                              ("F5", "pane.transfer"), ("<Control>r", "pane.refresh"),
                              ("BackSpace", "pane.up"), ("<Alt>Up", "pane.up"),
                              ("<Control><Shift>n", "pane.new-folder")):
            ctrl.add_shortcut(Gtk.Shortcut(trigger=Gtk.ShortcutTrigger.parse_string(accel),
                                           action=Gtk.NamedAction.new(action)))
        self.view.add_controller(ctrl)

    def transfer_label(self) -> str:
        return "Передать"

    def _menu_model(self, has_selection: bool) -> Gio.Menu:
        def item(text: str, action: str, accel: str = "") -> Gio.MenuItem:
            it = Gio.MenuItem.new(text, action)
            if accel:
                # Подпись клавиши справа от пункта меню.
                it.set_attribute_value("accel", GLib.Variant("s", accel))
            return it

        menu = Gio.Menu()
        if has_selection:
            sec = Gio.Menu()
            sec.append_item(item("Открыть", "pane.open"))
            sec.append_item(item(self.transfer_label(), "pane.transfer", "F5"))
            menu.append_section(None, sec)
            sec2 = Gio.Menu()
            sec2.append_item(item("Переименовать", "pane.rename", "F2"))
            sec2.append_item(item("Удалить", "pane.delete", "Delete"))
            sec2.append_item(item("Копировать путь", "pane.copy-path"))
            menu.append_section(None, sec2)
        sec3 = Gio.Menu()
        sec3.append_item(item("Новая папка", "pane.new-folder", "<Control><Shift>n"))
        sec3.append_item(item("Обновить", "pane.refresh", "<Control>r"))
        menu.append_section(None, sec3)
        return menu

    def _cell_at(self, widget: Gtk.Widget, x: float, y: float) -> _Cell | None:
        picked = widget.pick(x, y, Gtk.PickFlags.DEFAULT)
        while picked is not None and not isinstance(picked, _Cell):
            if picked is widget:
                return None
            picked = picked.get_parent()
        return picked

    def _on_right_click(self, gesture: Gtk.GestureClick, _n: int, x: float, y: float) -> None:
        cell = self._cell_at(self.view, x, y)
        if cell is not None and cell.position >= 0:
            if not self.selection.is_selected(cell.position):
                self.selection.select_item(cell.position, True)
        else:
            self.selection.unselect_all()
        # ColumnView неправильно размещает дочерние popover'ы (меню обрезалось),
        # поэтому прикрепляем меню к самой панели и пересчитываем координаты.
        point = Graphene_point(self.view, self, x, y) or (x, y)
        popover = Gtk.PopoverMenu.new_from_model(self._menu_model(bool(self.selected_items())))
        popover.set_parent(self)
        popover.set_has_arrow(False)
        popover.set_halign(Gtk.Align.START)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(point[0]), int(point[1]), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        popover.popup()
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def selected_items(self) -> list[FileItem]:
        bs = self.selection.get_selection()
        items = []
        for i in range(bs.get_size()):
            item = self.selection.get_item(bs.get_nth(i))
            if item is not None:
                items.append(item)
        return items

    def _on_activate(self, _view: Gtk.ColumnView, position: int) -> None:
        item = self.selection.get_item(position)
        if item is None:
            return
        if item.is_dir:
            self.navigate(item.path)
        else:
            self.open_file(item)

    def open_selected(self) -> None:
        items = self.selected_items()
        if len(items) == 1 and items[0].is_dir:
            self.navigate(items[0].path)
        elif items:
            self.open_file(items[0])

    def open_file(self, item: FileItem) -> None:
        """По умолчанию двойной клик по файлу = передать его на другую сторону."""
        self.request_transfer([item])

    def request_transfer(self, items: list[FileItem] | None = None) -> None:
        items = items if items is not None else self.selected_items()
        if not items:
            self.ctx.toast("Выберите файлы или папки")
            return
        if self.on_transfer:
            self.on_transfer(items)

    def action_copy_path(self) -> None:
        items = self.selected_items()
        text = "\n".join(i.path for i in items) if items else self.path
        self.get_clipboard().set(text)
        self.ctx.toast("Путь скопирован")

    def action_new_folder(self) -> None:
        if not self.can_modify():
            return
        prompt_text(self, "Новая папка", f"Будет создана в {self.path}", "Новая папка", "Создать",
                    self._create_folder, validate_filename)

    def _create_folder(self, name: str) -> None:
        target = self.join(self.path, name)
        self.run_fs(lambda: self.fs_mkdir(target), lambda _r: (
            self.ctx.toast(f"Папка «{name}» создана"), self.refresh(select=name)))

    def action_rename(self) -> None:
        items = self.selected_items()
        if len(items) != 1:
            self.ctx.toast("Выберите один элемент для переименования")
            return
        if not self.can_modify():
            return
        item = items[0]

        def do(new_name: str) -> None:
            if new_name == item.name:
                return
            dst = self.join(self.parent(item.path), new_name)
            self.run_fs(lambda: self.fs_rename(item.path, dst),
                        lambda _r: (self.ctx.toast("Переименовано"), self.refresh(select=new_name)))

        prompt_text(self, "Переименовать", item.name, item.name, "Переименовать", do,
                    validate_filename)

    def action_delete(self) -> None:
        items = self.selected_items()
        if not items or not self.can_modify():
            return
        if len(items) == 1:
            what = f"«{items[0].name}»"
            if items[0].is_dir:
                what = f"папку {what} со всем содержимым"
        else:
            what = f"{len(items)} объект(ов)"
        where = "с консоли" if self.is_remote else "с компьютера"
        confirm(self, "Удалить?", f"Будет удалено {what} {where}. Это действие нельзя отменить.",
                "Удалить", lambda: self._delete(items))

    def _delete(self, items: list[FileItem]) -> None:
        def work() -> None:
            for it in items:
                self.fs_delete(it)

        self.run_fs(work, lambda _r: (self.ctx.toast(f"Удалено: {len(items)}"), self.refresh()))

    def action_copy_path_text(self) -> str:
        return self.path

    # ================================================================ навигация
    def navigate(self, path: str, push_history: bool = True) -> None:
        path = self.normalize(path)
        if push_history and self.path and path != self.path:
            self.history.append(self.path)
            self.history = self.history[-50:]
        self.path = path
        self.path_entry.set_text(path)
        self.up_btn.set_sensitive(self.parent(path) != path)
        self.back_btn.set_sensitive(bool(self.history))
        if self.on_path_changed:
            self.on_path_changed(path)
        self.refresh()

    def go_up(self) -> None:
        parent = self.parent(self.path)
        if parent != self.path:
            current = self.name_of(self.path)
            self.navigate(parent)
            self._pending_select = current

    def go_back(self) -> None:
        if self.history:
            self.navigate(self.history.pop(), push_history=False)

    _pending_select: str | None = None

    def refresh(self, select: str | None = None) -> None:
        if select:
            self._pending_select = select
        if not self.ready():
            self.show_unavailable()
            return
        self._load_token += 1
        token = self._load_token
        path = self.path
        # Показываем спиннер, только если загрузка затянулась.
        GLib.timeout_add(250, lambda: (self._load_token == token and self._loading_visible(), False)[1])

        def done(items: list[FileItem]) -> None:
            if token != self._load_token:
                return
            self._populate(items)

        def fail(exc: BaseException) -> None:
            if token != self._load_token:
                return
            self.error_page.set_description(friendly_error(exc))
            self.stack.set_visible_child_name("error")
            self.footer.set_text(path)

        self.list_dir(path, done, fail)

    def _loading_visible(self) -> None:
        if self.stack.get_visible_child_name() != "list" or self.store.get_n_items() == 0:
            self.stack.set_visible_child_name("loading")

    def _populate(self, items: list[FileItem]) -> None:
        self.store.splice(0, self.store.get_n_items(), items)
        # Колонку дат показываем, только если сервер их вообще сообщает.
        self.date_col.set_visible(not items or any(_valid_time(i.mtime) for i in items))
        visible = self.sorted.get_n_items()
        self.stack.set_visible_child_name("list" if visible else "empty")
        self._update_footer()
        target = self._pending_select
        self._pending_select = None
        if target:
            for i in range(visible):
                it = self.sorted.get_item(i)
                if it.name == target:
                    self.selection.select_item(i, True)
                    self.view.scroll_to(i, None, Gtk.ListScrollFlags.FOCUS, None)
                    break

    def _update_footer(self) -> None:
        total = self.sorted.get_n_items()
        sel = self.selected_items()
        if sel:
            size = sum(i.size for i in sel if not i.is_dir)
            text = f"Выбрано: {len(sel)} из {total}"
            if size:
                text += f" · {human_size(size)}"
        else:
            dirs = sum(1 for i in range(total) if self.sorted.get_item(i).is_dir)
            text = f"Папок: {dirs} · Файлов: {total - dirs}"
        self.footer.set_text(text)

    def show_unavailable(self) -> None:
        self.stack.set_visible_child_name("error")

    # ================================================================ DnD
    def _install_dnd(self) -> None:
        source = Gtk.DragSource(actions=Gdk.DragAction.COPY)
        source.connect("prepare", self._on_drag_prepare)
        source.connect("drag-begin", self._on_drag_begin)
        source.connect("drag-end", self._on_drag_end)
        self.view.add_controller(source)

        target = Gtk.DropTarget.new(GObject.TYPE_NONE, Gdk.DragAction.COPY)
        target.set_gtypes(self.accepted_drop_types())
        target.connect("drop", self._on_drop)
        target.connect("enter", self._on_drop_enter)
        target.connect("leave", lambda *_a: self.remove_css_class("drop-hover"))
        self.add_controller(target)

    def accepted_drop_types(self) -> list[GObject.GType]:
        return [GObject.TYPE_STRING]

    def _on_drag_prepare(self, _src: Gtk.DragSource, x: float, y: float) -> Gdk.ContentProvider | None:
        cell = self._cell_at(self.view, x, y)
        if cell is None or cell.position < 0:
            return None
        if not self.selection.is_selected(cell.position):
            self.selection.select_item(cell.position, True)
        items = self.selected_items()
        if not items:
            return None
        self._drag_items = items
        return self.drag_content(items)

    def _on_drag_begin(self, src: Gtk.DragSource, _drag: Gdk.Drag) -> None:
        global _drag_origin
        _drag_origin = self
        items = getattr(self, "_drag_items", [])
        icon = "folder" if items and items[0].is_dir else "text-x-generic"
        theme = Gtk.IconTheme.get_for_display(self.get_display())
        paintable = theme.lookup_icon(icon, None, 48, 1, Gtk.TextDirection.NONE, 0)
        src.set_icon(paintable, 0, 0)

    def _on_drag_end(self, *_a: object) -> None:
        global _drag_origin
        _drag_origin = None

    def _on_drop_enter(self, _t: Gtk.DropTarget, _x: float, _y: float) -> Gdk.DragAction:
        if _drag_origin is self:
            return Gdk.DragAction(0)
        self.add_css_class("drop-hover")
        return Gdk.DragAction.COPY

    def _drop_dest(self, x: float, y: float) -> str:
        """Если отпустили над папкой — копируем в неё."""
        point = Graphene_point(self, self.view, x, y)
        if point is not None:
            cell = self._cell_at(self.view, *point)
            if cell is not None and cell.item is not None and cell.item.is_dir:
                return cell.item.path
        return self.path

    def _on_drop(self, _t: Gtk.DropTarget, value: object, x: float, y: float) -> bool:
        self.remove_css_class("drop-hover")
        if _drag_origin is self:
            return False
        dest = self._drop_dest(x, y)
        if isinstance(value, Gdk.FileList):
            paths = [f.get_path() for f in value.get_files() if f.get_path()]
            if paths and self.on_drop_paths:
                self.on_drop_paths(paths, dest)
                return True
            return False
        if isinstance(value, str) and value.startswith(REMOTE_DND_PREFIX):
            try:
                data = json.loads(value[len(REMOTE_DND_PREFIX):])
                sources = [Source(d["path"], d["is_dir"], d.get("size", 0)) for d in data]
            except (ValueError, KeyError):
                return False
            if self.on_drop_remote:
                self.on_drop_remote(sources, dest)
                return True
        return False

    # ================================================================ абстрактные
    def ready(self) -> bool:
        return True

    def can_modify(self) -> bool:
        return True

    def normalize(self, path: str) -> str:
        raise NotImplementedError

    def join(self, base: str, name: str) -> str:
        raise NotImplementedError

    def parent(self, path: str) -> str:
        raise NotImplementedError

    def name_of(self, path: str) -> str:
        raise NotImplementedError

    def list_dir(self, path: str, done, fail) -> None:
        raise NotImplementedError

    def run_fs(self, work: Callable[[], object], done: Callable[[object], object]) -> None:
        raise NotImplementedError

    def fs_mkdir(self, path: str) -> None:
        raise NotImplementedError

    def fs_rename(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def fs_delete(self, item: FileItem) -> None:
        raise NotImplementedError

    def drag_content(self, items: list[FileItem]) -> Gdk.ContentProvider:
        raise NotImplementedError


def Graphene_point(pane: Gtk.Widget, target: Gtk.Widget, x: float, y: float):
    """Перевести координаты из системы панели в систему target."""
    ok, point = pane.compute_point(target, _gpoint(x, y))
    if not ok:
        return None
    return point.x, point.y


def _gpoint(x: float, y: float):
    from gi.repository import Graphene
    p = Graphene.Point()
    p.x, p.y = x, y
    return p


def _valid_time(ts: float | None) -> bool:
    return ts is not None and ts > 315532800  # позже 01.01.1980


def _cmp(a, b) -> int:
    return (a > b) - (a < b)


# ==================================================================== локальная панель

class LocalPane(FilePane):
    is_remote = False

    def __init__(self, ctx: AppContext):
        super().__init__(ctx, "Этот компьютер", str(Path.home()), "computer-symbolic")
        self.home = str(Path.home())
        hidden = Gtk.ToggleButton(icon_name="view-reveal-symbolic", tooltip_text="Скрытые файлы")
        hidden.add_css_class("flat")
        hidden.connect("toggled", self._toggle_hidden)
        self.header_actions.prepend(hidden)
        self.header_actions.prepend(button(icon="folder-open-symbolic", css=("flat",),
                                           tooltip="Открыть в Файлах",
                                           on_click=lambda _b: self._open_in_system()))
        start = ctx.settings.local_dir if os.path.isdir(ctx.settings.local_dir) else self.home
        self.navigate(start)

    def _toggle_hidden(self, btn: Gtk.ToggleButton) -> None:
        self.show_hidden = btn.get_active()
        self.filter.changed(Gtk.FilterChange.DIFFERENT)
        self._update_footer()
        self.stack.set_visible_child_name("list" if self.sorted.get_n_items() else "empty")

    def _open_in_system(self) -> None:
        from .widgets import open_local_folder
        open_local_folder(self.path)

    def transfer_label(self) -> str:
        return "Загрузить на Switch"

    def normalize(self, path: str) -> str:
        path = os.path.abspath(os.path.expanduser(path or self.home))
        return path

    def join(self, base: str, name: str) -> str:
        return os.path.join(base, name)

    def parent(self, path: str) -> str:
        return os.path.dirname(path) or path

    def name_of(self, path: str) -> str:
        return os.path.basename(path)

    def navigate(self, path: str, push_history: bool = True) -> None:
        super().navigate(path, push_history)
        self.subtitle_label.set_text(self.path)
        self.ctx.settings.local_dir = self.path

    def list_dir(self, path: str, done, fail) -> None:
        def work() -> list[FileItem]:
            items = []
            with os.scandir(path) as it:
                for e in it:
                    try:
                        is_dir = e.is_dir()
                        st = e.stat()
                        items.append(FileItem(e.name, e.path, is_dir, 0 if is_dir else st.st_size,
                                              st.st_mtime))
                    except OSError:
                        continue
            return items

        run_async(work, done, fail)

    def run_fs(self, work, done) -> None:
        run_async(work, done, lambda exc: self.ctx.toast(f"Ошибка: {exc}"))

    def fs_mkdir(self, path: str) -> None:
        os.mkdir(path)

    def fs_rename(self, src: str, dst: str) -> None:
        if os.path.exists(dst):
            raise FileExistsError("Файл с таким именем уже существует")
        os.rename(src, dst)

    def fs_delete(self, item: FileItem) -> None:
        if item.is_dir and not os.path.islink(item.path):
            shutil.rmtree(item.path)
        else:
            os.remove(item.path)

    def drag_content(self, items: list[FileItem]) -> Gdk.ContentProvider:
        files = [Gio.File.new_for_path(i.path) for i in items]
        file_list = Gdk.FileList.new_from_list(files)
        return Gdk.ContentProvider.new_for_value(GObject.Value(Gdk.FileList, file_list))

    def accepted_drop_types(self) -> list[GObject.GType]:
        return [GObject.TYPE_STRING]


# ==================================================================== удалённая панель

class RemotePane(FilePane):
    is_remote = True

    def __init__(self, ctx: AppContext, title: str = "Nintendo Switch", subtitle: str = "SD-карта",
                 root_getter: Callable[[], str] | None = None):
        super().__init__(ctx, title, subtitle, "drive-removable-media-symbolic", "red")
        self._root_getter = root_getter or (lambda: ctx.session.sd_root)
        self.display_names: Callable[[str, str], str | None] | None = None
        self.offline_page = disconnected_status(ctx)
        self.stack.add_named(self.offline_page, "offline")
        ctx.session.connect("state-changed", self._on_state)
        ctx.session.connect("remote-changed", self._on_remote_changed)
        self.path = "/"
        if ctx.session.sd_ready:
            self.reset_home()
        else:
            self.show_unavailable()

    def reset_home(self) -> None:
        self.home = rnorm(self._root_getter())
        self.history.clear()
        self.navigate(self.home, push_history=False)

    def _on_state(self, session, _state: int) -> None:
        if session.sd_ready:
            if self.home != rnorm(self._root_getter()):
                self.reset_home()
            else:
                self.refresh()
        else:
            self.show_unavailable()

    def _on_remote_changed(self, _s, path: str) -> None:
        if not self.get_mapped():
            return
        if path == "/" or rnorm(path) == self.path or rparent(rnorm(path)) == self.path:
            self.refresh()

    def ready(self) -> bool:
        return self.ctx.session.sd_ready

    def can_modify(self) -> bool:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return False
        return True

    def show_unavailable(self) -> None:
        self.store.remove_all()
        self.stack.set_visible_child_name("offline")
        self.footer.set_text("Нет подключения")

    def transfer_label(self) -> str:
        return "Скачать на ПК"

    def normalize(self, path: str) -> str:
        return rnorm(path)

    def join(self, base: str, name: str) -> str:
        return rjoin(base, name)

    def parent(self, path: str) -> str:
        return rparent(path)

    def name_of(self, path: str) -> str:
        return rname(path)

    def list_dir(self, path: str, done, fail) -> None:
        def op(client: FtpClient) -> list[FileItem]:
            items = []
            for e in client.list_dir(path):
                display = None
                if self.display_names:
                    display = self.display_names(path, e.name)
                items.append(FileItem(e.name, e.path, e.is_dir, e.size,
                                      e.mtime.timestamp() if e.mtime else None, display))
            return items

        self.ctx.session.run(op, done, fail)

    def run_fs(self, work, done) -> None:
        self.ctx.session.run(lambda _c: work(), done,
                             lambda exc: self.ctx.toast(f"Ошибка: {friendly_error(exc)}"))

    @property
    def client(self) -> FtpClient:
        assert self.ctx.session.client is not None
        return self.ctx.session.client

    def fs_mkdir(self, path: str) -> None:
        self.client.mkdir(path)

    def fs_rename(self, src: str, dst: str) -> None:
        self.client.rename(src, dst)

    def fs_delete(self, item: FileItem) -> None:
        self.client.delete(item.path, item.is_dir)

    def drag_content(self, items: list[FileItem]) -> Gdk.ContentProvider:
        data = [{"path": i.path, "is_dir": i.is_dir, "size": i.size} for i in items]
        payload = REMOTE_DND_PREFIX + json.dumps(data, ensure_ascii=False)
        return Gdk.ContentProvider.new_for_value(GObject.Value(GObject.TYPE_STRING, payload))

    def accepted_drop_types(self) -> list[GObject.GType]:
        return [Gdk.FileList, GObject.TYPE_STRING]
