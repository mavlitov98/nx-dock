"""Переиспользуемые виджеты и диалоги."""

from __future__ import annotations

import zlib
from pathlib import Path
from typing import Callable

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from ..core.tasks import run_async
from .context import AppContext


def label(text: str = "", css: tuple[str, ...] | list[str] = (), xalign: float = 0.0,
          wrap: bool = False, ellipsize: bool = False, selectable: bool = False) -> Gtk.Label:
    lbl = Gtk.Label(label=text, xalign=xalign)
    for c in css:
        lbl.add_css_class(c)
    if wrap:
        lbl.set_wrap(True)
        lbl.set_wrap_mode(2)  # WORD_CHAR
    if ellipsize:
        from gi.repository import Pango
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
    if selectable:
        lbl.set_selectable(True)
    return lbl


class Clip(Gtk.Widget):
    """Обёртка, которая может стать уже своего содержимого: лишнее обрезается.

    Подписи в свёрнутой боковой панели уезжают под край, а не сжимаются и не переносятся —
    значки при этом остаются на месте.
    """

    def __init__(self, child: Gtk.Widget):
        super().__init__(overflow=Gtk.Overflow.HIDDEN, hexpand=child.get_hexpand())
        self.child = child
        child.set_parent(self)

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            _mn, nat, _b1, _b2 = self.child.measure(orientation, -1)
            return 0, nat, -1, -1
        cmin = self.child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        return self.child.measure(orientation, max(for_size, cmin) if for_size >= 0 else -1)

    def do_size_allocate(self, width, height, baseline):
        cmin = self.child.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
        self.child.allocate(max(width, cmin), height, baseline, None)

    def do_dispose(self):
        if self.child is not None:
            self.child.unparent()
            self.child = None
        Gtk.Widget.do_dispose(self)


def icon_bubble(icon: str, color: str = "", size: int = 20) -> Gtk.Widget:
    img = Gtk.Image.new_from_icon_name(icon)
    img.set_pixel_size(size)
    img.set_halign(Gtk.Align.CENTER)
    img.set_valign(Gtk.Align.CENTER)
    box = Gtk.CenterBox(halign=Gtk.Align.START, valign=Gtk.Align.CENTER, vexpand=False)
    box.add_css_class("nx-icon-bubble")
    if color:
        box.add_css_class(color)
    box.set_center_widget(img)
    return box


def tag(text: str, color: str = "") -> Gtk.Label:
    lbl = Gtk.Label(label=text.upper(), valign=Gtk.Align.CENTER)
    lbl.add_css_class("nx-tag")
    if color:
        lbl.add_css_class(color)
    return lbl


TAG_COLORS = {"Читы": "yellow", "ExeFS": "red", "Патчи ExeFS": "red", "RomFS": "", "Sysmodule": "green"}


def button(label_text: str = "", icon: str = "", css: tuple[str, ...] = (),
           tooltip: str = "", on_click: Callable[[Gtk.Button], None] | None = None) -> Gtk.Button:
    btn = Gtk.Button()
    if icon and label_text:
        btn.set_child(Adw.ButtonContent(icon_name=icon, label=label_text))
    elif icon:
        btn.set_icon_name(icon)
    else:
        btn.set_label(label_text)
    for c in css:
        btn.add_css_class(c)
    if tooltip:
        btn.set_tooltip_text(tooltip)
    if on_click:
        btn.connect("clicked", on_click)
    return btn


def gradient_class(seed: str) -> str:
    return f"nx-grad-{zlib.crc32(seed.encode()) % 8}"


def initials(name: str) -> str:
    words = [w for w in name.replace(":", " ").replace("-", " ").split() if w[:1].isalnum()]
    skip = {"the", "of", "and", "a"}
    letters = [w[0] for w in words if w.lower() not in skip][:2]
    return "".join(letters).upper() or "?"


class GameCover(Gtk.Overlay):
    """Обложка игры: иконка из eShop (кэшируется) или градиент с инициалами."""

    def __init__(self, ctx: AppContext, title_id: str, name: str, width: int, height: int,
                 css: str = "nx-cover"):
        super().__init__()
        self.set_size_request(width, height)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        if width < 150:
            self.set_halign(Gtk.Align.CENTER)
            self.set_valign(Gtk.Align.CENTER)
            # Явный запрет: иначе растяжение подписи внутри «всплывает» и обложка уезжает.
            self.set_hexpand(False)
            self.set_vexpand(False)
        self.add_css_class(css)
        fallback = Gtk.Box()
        fallback.add_css_class(gradient_class(title_id or name))
        fallback.add_css_class(css)
        lbl = Gtk.Label(label=initials(name), halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER,
                        hexpand=True)
        fallback.set_size_request(width, height)
        lbl.add_css_class("nx-cover-fallback")
        # Размер инициалов по размеру обложки, чтобы они не раздвигали маленькую обложку.
        if width < 60:
            lbl.add_css_class("tiny")
        elif width < 150:
            lbl.add_css_class("medium")
        fallback.append(lbl)
        self.set_child(fallback)
        self._picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
        self._picture.add_css_class(css)
        self._picture.set_visible(False)
        self.add_overlay(self._picture)
        self._load(ctx, title_id)

    def _load(self, ctx: AppContext, tid: str) -> None:
        if not tid:
            return
        cached = ctx.covers.cached(tid)
        if cached:
            self._show(cached)
            return
        if not ctx.settings.download_covers:
            return
        info = ctx.titledb.get(tid)
        if not info or not info.icon_url:
            return
        run_async(lambda: ctx.covers.fetch(info.title_id, info.icon_url),
                  lambda p: p and self._show(p))

    def _show(self, path: Path) -> None:
        try:
            texture = Gdk.Texture.new_from_filename(str(path))
        except GLib.Error:
            return
        self._picture.set_paintable(texture)
        self._picture.set_visible(True)


# ---------------------------------------------------------------- диалоги

def confirm(parent: Gtk.Widget, heading: str, body: str, confirm_label: str,
            on_confirm: Callable[[], None], destructive: bool = True,
            extra: Gtk.Widget | None = None) -> Adw.AlertDialog:
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Отмена")
    dialog.add_response("ok", confirm_label)
    dialog.set_response_appearance(
        "ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("cancel" if destructive else "ok")
    dialog.set_close_response("cancel")
    if extra is not None:
        dialog.set_extra_child(extra)

    def on_response(_d: Adw.AlertDialog, response: str) -> None:
        if response == "ok":
            on_confirm()

    dialog.connect("response", on_response)
    dialog.present(parent)
    return dialog


def prompt_text(parent: Gtk.Widget, heading: str, body: str, initial: str, confirm_label: str,
                on_done: Callable[[str], None], validate: Callable[[str], str | None] | None = None
                ) -> None:
    dialog = Adw.AlertDialog(heading=heading, body=body)
    entry = Gtk.Entry(text=initial, activates_default=True)
    entry.set_margin_top(6)
    error = Gtk.Label(xalign=0)
    error.add_css_class("error")
    error.add_css_class("caption")
    error.set_visible(False)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.append(entry)
    box.append(error)
    dialog.set_extra_child(box)
    dialog.add_response("cancel", "Отмена")
    dialog.add_response("ok", confirm_label)
    dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("ok")
    dialog.set_close_response("cancel")

    def check(*_a: object) -> None:
        text = entry.get_text().strip()
        msg = None
        if not text:
            msg = ""
        elif validate:
            msg = validate(text)
        dialog.set_response_enabled("ok", msg is None)
        error.set_visible(bool(msg))
        error.set_text(msg or "")

    entry.connect("changed", check)
    check()

    def on_response(_d: Adw.AlertDialog, response: str) -> None:
        if response == "ok":
            on_done(entry.get_text().strip())

    dialog.connect("response", on_response)
    dialog.present(parent)
    # Выделяем имя без расширения, как в файловых менеджерах.
    def focus() -> bool:
        entry.grab_focus()
        dot = initial.rfind(".")
        entry.select_region(0, dot if dot > 0 else -1)
        return False
    GLib.idle_add(focus)


def validate_filename(name: str) -> str | None:
    if "/" in name:
        return "Имя не может содержать «/»"
    if name in (".", ".."):
        return "Недопустимое имя"
    return None


def choose_folder(parent: Gtk.Window, title: str, on_done: Callable[[str], None],
                  initial: str | None = None) -> None:
    dialog = Gtk.FileDialog(title=title, modal=True)
    if initial:
        dialog.set_initial_folder(Gio.File.new_for_path(initial))

    def done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            f = d.select_folder_finish(res)
        except GLib.Error:
            return
        if f and f.get_path():
            on_done(f.get_path())

    dialog.select_folder(parent, None, done)


def choose_files(parent: Gtk.Window, title: str, on_done: Callable[[list[str]], None],
                 patterns: list[tuple[str, list[str]]] | None = None,
                 multiple: bool = True) -> None:
    dialog = Gtk.FileDialog(title=title, modal=True)
    if patterns:
        store = Gio.ListStore.new(Gtk.FileFilter)
        for name, globs in patterns:
            ff = Gtk.FileFilter(name=name)
            for g in globs:
                ff.add_pattern(g)
            store.append(ff)
        dialog.set_filters(store)

    def done(d: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            if multiple:
                model = d.open_multiple_finish(res)
                files = [model.get_item(i) for i in range(model.get_n_items())]
            else:
                files = [d.open_finish(res)]
        except GLib.Error:
            return
        paths = [f.get_path() for f in files if f and f.get_path()]
        if paths:
            on_done(paths)

    if multiple:
        dialog.open_multiple(parent, None, done)
    else:
        dialog.open(parent, None, done)


def open_local_folder(path: str) -> None:
    try:
        Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(path).get_uri(), None)
    except GLib.Error:
        pass


def section_title(text: str) -> Gtk.Label:
    return label(text.upper(), ("nx-section-title",))


def scrolled(child: Gtk.Widget) -> Gtk.ScrolledWindow:
    sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
    sw.set_child(child)
    return sw


def disconnected_status(ctx: AppContext, title: str = "Нет подключения к консоли") -> Adw.StatusPage:
    status = Adw.StatusPage(
        icon_name="network-offline-symbolic", title=title,
        description="Запустите DBI на Switch и подключитесь по Wi-Fi или USB-кабелю.")
    btn = button("Подключиться", "insert-link-symbolic", ("nx-primary", "pill"),
                  on_click=lambda _b: ctx.navigate("connect"))
    btn.set_halign(Gtk.Align.CENTER)
    status.set_child(btn)
    status.add_css_class("nx-empty")
    return status


def page_head(title: str, subtitle: str = "") -> tuple[Gtk.Box, Gtk.Label, Gtk.Box]:
    """Шапка страницы: (шапка, подзаголовок, контейнер кнопок справа)."""
    header = Gtk.Box(spacing=10)
    titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
    titles.append(label(title, ("nx-page-title",)))
    sub = label(subtitle, ("nx-page-sub",), wrap=True)
    titles.append(sub)
    header.append(titles)
    actions = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
    header.append(actions)
    return header, sub, actions


def card(title: str, subtitle: str = "", icon: str = "", color: str = "",
         spacing: int = 14) -> tuple[Gtk.Box, Gtk.Box]:
    """Карточка с заголовком: (карточка, шапка — в её конец можно добавить кнопки)."""
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    box.add_css_class("nx-card")
    head = Gtk.Box(spacing=12)
    if icon:
        head.append(icon_bubble(icon, color))
    ht = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
    ht.append(label(title, ("nx-pane-title",)))
    if subtitle:
        ht.append(label(subtitle, ("nx-dim", "caption"), wrap=True))
    head.append(ht)
    box.append(head)
    return box, head


def alert(parent: Gtk.Widget, heading: str, body: str) -> None:
    d = Adw.AlertDialog(heading=heading, body=body)
    d.add_response("ok", "Понятно")
    d.present(parent)


def format_date(dt) -> str:
    return dt.strftime("%d.%m.%Y, %H:%M")


def offline_hint(ctx: AppContext, text: str = "Подключитесь к консоли, чтобы выбрать папки") -> Gtk.Box:
    """Компактная заглушка «нет подключения» для карточек (StatusPage там не помещается)."""
    box = Gtk.Box(spacing=14)
    box.add_css_class("nx-offline-hint")
    box.append(icon_bubble("network-offline-symbolic", "red"))
    t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
    t.append(label("Нет подключения к консоли", ("heading",)))
    t.append(label(text, ("nx-dim", "caption"), wrap=True))
    box.append(t)
    btn = button("Подключиться", "insert-link-symbolic", ("nx-primary",),
                 on_click=lambda _b: ctx.navigate("connect"))
    btn.set_valign(Gtk.Align.CENTER)
    box.append(btn)
    return box
