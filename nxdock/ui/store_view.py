"""Магазин homebrew внутри страницы Homebrew: каталог, карточка приложения, установка."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from ..core import store
from ..core.ftp_client import friendly_error
from ..core.paths import human_size, plural
from ..core.store import StorePackage
from ..core.tasks import run_async
from ..core.transfers import Direction, JobStatus, TransferJob
from .context import AppContext
from .widgets import alert, button, confirm, gradient_class, initials, label, tag

CARD_W, BANNER_H = 256, 150
PAGE = 48  # карточек за раз: картинки грузятся только для показанных

SORTS = (("popular", "Популярные"), ("new", "Недавно обновлённые"), ("name", "По названию"))

# Состояние пакета на консоли
NOT_INSTALLED, INSTALLED, UPDATE, BUSY = range(4)


def _set_image(target: Gtk.Picture, path: Path | None) -> bool:
    if path is not None:
        try:
            target.set_paintable(Gdk.Texture.new_from_filename(str(path)))
        except GLib.Error:
            pass
    return False


class _Aspect(Gtk.Widget):
    """Высота по ширине в заданной пропорции: растянутая карточка не обрезает картинку."""

    def __init__(self, child: Gtk.Widget, ratio: float, natural_width: int):
        super().__init__(overflow=Gtk.Overflow.HIDDEN, hexpand=True)
        self.child, self.ratio, self.natural_width = child, ratio, natural_width
        child.set_parent(self)

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 0, self.natural_width, -1, -1
        width = for_size if for_size >= 0 else self.natural_width
        h = round(width * self.ratio)
        return h, h, -1, -1

    def do_size_allocate(self, width, height, baseline):
        self.child.allocate(width, height, baseline, None)

    def do_dispose(self):
        if self.child is not None:
            self.child.unparent()
            self.child = None
        Gtk.Widget.do_dispose(self)


def _banner(pkg: StorePackage, width: int, height: int, css: str) -> Gtk.Widget:
    """Картинка пакета 256×150 с запасным градиентом, пока она грузится (или если её нет).

    height=0 — высота по ширине в пропорции картинки (карточки разной ширины).
    """
    over = Gtk.Overlay()
    if height:
        over.set_size_request(width, height)
    over.set_overflow(Gtk.Overflow.HIDDEN)
    over.add_css_class(css)
    fallback = Gtk.Box()
    fallback.add_css_class(gradient_class(pkg.name))
    fallback.add_css_class(css)
    lbl = Gtk.Label(label=initials(pkg.title), hexpand=True, halign=Gtk.Align.CENTER,
                    valign=Gtk.Align.CENTER)
    lbl.add_css_class("nx-cover-fallback")
    lbl.add_css_class("medium")
    fallback.append(lbl)
    over.set_child(fallback)
    pic = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
    pic.add_css_class(css)
    over.add_overlay(pic)
    store.fetch_image(pkg, "icon", lambda p: GLib.idle_add(_set_image, pic, p))
    return over if height else _Aspect(over, BANNER_H / CARD_W, width)


class StoreCard(Gtk.FlowBoxChild):
    def __init__(self, view: "StoreView", pkg: StorePackage):
        super().__init__()
        self.pkg = pkg
        self.view = view
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("nx-game-card")
        card.set_size_request(CARD_W, -1)
        card.set_overflow(Gtk.Overflow.HIDDEN)
        card.append(_banner(pkg, CARD_W, 0, "nx-cover"))

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for side in ("top", "bottom", "start", "end"):
            getattr(info, f"set_margin_{side}")(12)
        # Подписи с ограничением ширины: иначе длинное название или версия раздувает
        # карточку, а с ней и все карточки сетки (они одинаковой ширины) — колонок меньше.
        name = label(pkg.title, ("nx-game-name",), ellipsize=True)
        name.set_max_width_chars(18)
        info.append(name)
        desc = label(pkg.description or pkg.author, ("nx-dim", "caption"), wrap=True)
        desc.set_lines(2)
        desc.set_ellipsize(Pango.EllipsizeMode.END)
        desc.set_max_width_chars(24)
        desc.set_valign(Gtk.Align.START)
        desc.set_vexpand(True)
        info.append(desc)

        bottom = Gtk.Box(spacing=8, margin_top=6)
        meta = Gtk.Box(spacing=6, hexpand=True, valign=Gtk.Align.CENTER)
        meta.append(tag(pkg.category_title))
        version = label(f"v{pkg.version.lstrip('vV')}" if pkg.version else "",
                        ("nx-game-id",), ellipsize=True)
        version.set_max_width_chars(8)
        meta.append(version)
        bottom.append(meta)
        self.action_slot = Gtk.Box(valign=Gtk.Align.CENTER)
        bottom.append(self.action_slot)
        info.append(bottom)
        card.append(info)
        self.set_child(card)
        self.set_tooltip_text(f"{pkg.title} · {pkg.author}" if pkg.author else pkg.title)
        self.sync()

    def sync(self) -> None:
        while (c := self.action_slot.get_first_child()) is not None:
            self.action_slot.remove(c)
        self.action_slot.append(self.view.action_widget(self.pkg, compact=True))


class StoreView(Gtk.Box):
    """Вкладка «Магазин». installed_binaries — пути .nro на SD (от корня) → версия из NRO."""

    def __init__(self, ctx: AppContext, installed_binaries: Callable[[], dict[str, str]],
                 on_changed: Callable[[], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self.installed_binaries = installed_binaries
        self.on_changed = on_changed
        self.packages: list[StorePackage] = []
        self.installed: dict[str, str] = {}   # установлено магазином: имя → версия
        self.busy: set[str] = set()
        self.cards: dict[str, StoreCard] = {}
        self._shown = 0
        self._filtered: list[StorePackage] = []
        self._loading = False
        self._dialog: StoreDialog | None = None

        bar = Gtk.Box(spacing=10)
        self.search = Gtk.SearchEntry(placeholder_text="Поиск по названию, автору или описанию",
                                      hexpand=True)
        self.search.add_css_class("nx-search")
        self.search.connect("search-changed", lambda *_a: self._apply())
        bar.append(self.search)
        cats = ["Все категории"] + list(store.CATEGORIES.values()) + [store.OTHER_CATEGORY]
        self.category = Gtk.DropDown.new_from_strings(cats)
        self.category.set_tooltip_text("Категория")
        self.category.connect("notify::selected", lambda *_a: self._apply())
        bar.append(self.category)
        self.sort = Gtk.DropDown.new_from_strings([t for _k, t in SORTS])
        self.sort.set_tooltip_text("Сортировка")
        self.sort.connect("notify::selected", lambda *_a: self._apply())
        bar.append(self.sort)
        self.append(bar)

        self.summary = label("", ("nx-dim", "caption"))
        self.append(self.summary)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               vhomogeneous=False)
        # Stack включает обрезку на время перехода и не снимает её: приподнятая при
        # наведении карточка первого ряда срезалась бы по верхнему краю.
        self.stack.connect("notify::transition-running", lambda st, _p: st.set_overflow(
            Gtk.Overflow.HIDDEN if st.get_transition_running() else Gtk.Overflow.VISIBLE))
        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          halign=Gtk.Align.CENTER, margin_top=60)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        loading.append(sp)
        loading.append(label("Загружаем каталог…", ("nx-dim",), xalign=0.5))
        self.stack.add_named(loading, "loading")

        grid_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                min_children_per_line=1, max_children_per_line=12,
                                column_spacing=16, row_spacing=18, valign=Gtk.Align.START)
        self.flow.add_css_class("nx-games")
        self.flow.connect("child-activated", lambda _f, c: self.open_package(c.pkg))
        grid_box.append(self.flow)
        self.more_btn = button("Показать ещё", css=("nx-soft",),
                               on_click=lambda _b: self._show_more())
        self.more_btn.set_halign(Gtk.Align.CENTER)
        grid_box.append(self.more_btn)
        self.stack.add_named(grid_box, "grid")

        self.nothing = Adw.StatusPage(icon_name="edit-find-symbolic", title="Ничего не найдено",
                                      description="Попробуйте другое название или категорию")
        self.nothing.add_css_class("compact")
        self.stack.add_named(self.nothing, "nothing")
        self.error = Adw.StatusPage(icon_name="network-offline-symbolic",
                                    title="Каталог недоступен")
        self.error.add_css_class("compact")
        retry = button("Повторить", "view-refresh-symbolic", ("nx-soft", "pill"),
                       on_click=lambda _b: self.load(force=True))
        retry.set_halign(Gtk.Align.CENTER)
        self.error.set_child(retry)
        self.stack.add_named(self.error, "error")
        self.append(self.stack)

        self.append(label("Каталог fortheusers — тот же, что у HB App Store на консоли. "
                          "Установленное отсюда видно и в HB App Store.",
                          ("nx-dim", "caption"), wrap=True))

    # ================================================================ каталог
    def on_shown(self) -> None:
        if not self.packages and not self._loading:
            self.load()
        self.refresh_installed()

    def load(self, force: bool = False) -> None:
        self._loading = True
        if not self.packages:
            self.stack.set_visible_child_name("loading")

        def done(pkgs: list[StorePackage]) -> None:
            self._loading = False
            self.packages = pkgs
            self._apply()

        def fail(exc: BaseException) -> None:
            self._loading = False
            self.error.set_description(friendly_error(exc))
            self.stack.set_visible_child_name("error")

        run_async(lambda: store.fetch_catalog(0 if force else store.REPO_TTL), done, fail)

    def refresh_installed(self) -> None:
        """Перечитать, что установлено через магазин (здесь или в HB App Store на консоли)."""
        session = self.ctx.session
        if not session.sd_ready:
            self.installed = {}
            self._sync_cards()
            return
        sd_root = session.sd_root

        def done(found: dict[str, str]) -> None:
            self.installed = found
            self._sync_cards()

        session.run(lambda c: store.installed_versions(c, sd_root), done,
                    lambda _e: self._sync_cards())

    def _apply(self) -> None:
        if not self.packages:
            return
        q = self.search.get_text().strip().lower()
        cat_i = self.category.get_selected()
        cats = list(store.CATEGORIES.values()) + [store.OTHER_CATEGORY]
        cat = cats[cat_i - 1] if cat_i > 0 else ""
        out = [p for p in self.packages
               if (not cat or p.category_title == cat)
               and (not q or q in p.title.lower() or q in p.name.lower()
                    or q in p.author.lower() or q in p.description.lower())]
        key = SORTS[self.sort.get_selected()][0]
        if key == "popular":
            out.sort(key=lambda p: -p.downloads)
        elif key == "new":
            out.sort(key=lambda p: p.updated_key, reverse=True)
        else:
            out.sort(key=lambda p: p.title.lower())
        if q:  # совпадение в названии — выше совпадения в описании
            out.sort(key=lambda p: not (q in p.title.lower() or q in p.name.lower()))
        self._filtered = out
        self.flow.remove_all()
        self.cards.clear()
        self._shown = 0
        self.summary.set_text(plural(len(out), "приложение", "приложения", "приложений")
                              + (" по запросу" if q or cat else " в каталоге"))
        if not out:
            self.stack.set_visible_child_name("nothing")
            self.more_btn.set_visible(False)
            return
        self.stack.set_visible_child_name("grid")
        self._show_more()

    def _show_more(self) -> None:
        for pkg in self._filtered[self._shown:self._shown + PAGE]:
            card = StoreCard(self, pkg)
            self.cards[pkg.name] = card
            self.flow.append(card)
        self._shown = min(len(self._filtered), self._shown + PAGE)
        left = len(self._filtered) - self._shown
        self.more_btn.set_visible(left > 0)
        self.more_btn.set_label(f"Показать ещё ({left})")

    # ================================================================ состояние пакета
    def state(self, pkg: StorePackage) -> tuple[int, str]:
        """(состояние, установленная версия)."""
        if pkg.name in self.busy:
            return BUSY, ""
        version: str | None = self.installed.get(pkg.name)
        if version is None and pkg.binary not in ("", "none"):
            version = self.installed_binaries().get(pkg.binary.lstrip("/").lower())
        if version is None:
            return NOT_INSTALLED, ""
        return (UPDATE if store.is_newer(pkg.version, version) else INSTALLED), version

    def action_widget(self, pkg: StorePackage, compact: bool) -> Gtk.Widget:
        st, _ver = self.state(pkg)
        css = ("nx-compact",) if compact else ()
        if st == BUSY:
            w = button("Установка…", css=css + ("nx-soft",))
            w.set_sensitive(False)
            return w
        if st == INSTALLED:
            chip = label("Установлено", ("nx-chip", "success"))
            chip.set_valign(Gtk.Align.CENTER)
            return chip
        text = "Обновить" if st == UPDATE else "Установить"
        icon = "software-update-available-symbolic" if st == UPDATE else "folder-download-symbolic"
        return button(text, icon, css + ("suggested-action",),
                      on_click=lambda _b: self.install(pkg))

    def app_meta_changed(self) -> None:
        """Прочитана версия из .nro на консоли — сравнение с каталогом могло измениться.
        Версии приходят пачкой по одной: перерисовываем карточки один раз за кадр."""
        if not getattr(self, "_sync_pending", False) and self.cards:
            self._sync_pending = True

            def run() -> bool:
                self._sync_pending = False
                self._sync_cards()
                return False

            GLib.idle_add(run)

    def _sync_cards(self) -> None:
        for card in self.cards.values():
            card.sync()
        if self._dialog is not None:
            self._dialog.sync()

    # ================================================================ действия
    def open_package(self, pkg: StorePackage) -> None:
        self._dialog = StoreDialog(self, pkg)
        self._dialog.connect("closed", lambda *_a: setattr(self, "_dialog", None))
        self._dialog.present(self)

    def install(self, pkg: StorePackage) -> None:
        session = self.ctx.session
        if not session.sd_ready:
            self.ctx.toast("Подключитесь к консоли, чтобы установить приложение")
            return
        sd_root = session.sd_root
        work_dir = store.STORE_DIR / "extract" / pkg.name

        def plan(client, job: TransferJob):
            last = [-1]

            def progress(done: int, total: int) -> None:
                pct = int(done * 100 / total) if total else 0
                if pct != last[0]:
                    last[0] = pct
                    job.report(f"Скачивание из магазина · {pct}%")

            job.report("Скачивание из магазина…")
            archive = store.download_zip(pkg, progress, job.cancel_event)
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir.mkdir(parents=True)
            entries = store.extract_package(archive, work_dir)
            if not entries:
                raise store.FtpError("В архиве пакета нет файлов для установки")
            return store.plan_install(client, sd_root, pkg, work_dir, entries)

        def finished(job: TransferJob) -> None:
            self.busy.discard(pkg.name)
            shutil.rmtree(work_dir, ignore_errors=True)
            if job.status == JobStatus.DONE:
                self.installed[pkg.name] = pkg.version
                self.ctx.toast(f"«{pkg.title}» установлен на консоль")
                self.on_changed()
            elif job.status == JobStatus.FAILED:
                alert(self, "Не удалось установить", f"{pkg.title}: {job.error}")
            self._sync_cards()

        self.busy.add(pkg.name)
        self._sync_cards()
        self.ctx.transfers.custom(Direction.UPLOAD, f"Магазин · {pkg.title} {pkg.version}",
                                  sd_root, plan, None, finished)

    def uninstall(self, pkg: StorePackage) -> None:
        session = self.ctx.session
        if not session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        sd_root = session.sd_root

        def do() -> None:
            self.busy.add(pkg.name)
            self._sync_cards()

            def done(n: int) -> None:
                self.busy.discard(pkg.name)
                self.installed.pop(pkg.name, None)
                self.ctx.toast(f"«{pkg.title}» удалён · {plural(n, 'файл', 'файла', 'файлов')}")
                self.on_changed()
                self._sync_cards()

            def fail(exc: BaseException) -> None:
                self.busy.discard(pkg.name)
                self._sync_cards()
                alert(self, "Не удалось удалить", friendly_error(exc))

            session.run(lambda c: store.uninstall(c, sd_root, pkg.name), done, fail)

        confirm(self, f"Удалить «{pkg.title}»?",
                "Будут удалены файлы, которые ставил этот пакет. Общие папки и настройки "
                "других программ не трогаются.", "Удалить", do)


class StoreDialog(Adw.Dialog):
    """Подробности о приложении: снимок экрана, описание, изменения, установка."""

    def __init__(self, view: StoreView, pkg: StorePackage):
        super().__init__(title=pkg.title, content_width=680, content_height=760)
        self.view = view
        self.pkg = pkg
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(24)
        box.set_margin_top(4)

        # Снимок экрана, если он есть в каталоге; иначе — картинка пакета (или заглушка).
        # Высота — по ширине окна в пропорции картинки: ничего не обрезается и не тянется.
        if pkg.screens > 0:
            pic = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
            icon = store.image_path(pkg, "icon")
            if icon.exists():
                _set_image(pic, icon)
            store.fetch_image(pkg, "screen",
                              lambda p: p and GLib.idle_add(_set_image, pic, p))
            shot = _Aspect(pic, 9 / 16, 640)  # пока картинка грузится — как экран Switch
            shot.add_css_class("nx-store-shot")

            def follow_image(picture: Gtk.Picture, _p, frame: _Aspect = shot) -> None:
                # «Снимки» в каталоге бывают любых пропорций (и широкие баннеры):
                # рамка подстраивается под картинку, слишком высокую ограничиваем.
                paint = picture.get_paintable()
                if paint and paint.get_intrinsic_width() > 0:
                    ratio = paint.get_intrinsic_height() / paint.get_intrinsic_width()
                    frame.ratio = min(ratio, 3 / 4)
                    frame.queue_resize()

            pic.connect("notify::paintable", follow_image)
        else:
            shot = _banner(pkg, 640, 0, "nx-store-shot")
        box.append(shot)

        head = Gtk.Box(spacing=16)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True,
                         valign=Gtk.Align.CENTER)
        titles.append(label(pkg.title, ("nx-detail-title",), wrap=True))
        if pkg.author:
            titles.append(label(pkg.author, ("nx-dim",), wrap=True))
        head.append(titles)
        self.actions = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
        head.append(self.actions)
        box.append(head)

        chips = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, column_spacing=6,
                            row_spacing=6, max_children_per_line=8)
        facts = [f"v{pkg.version.lstrip('vV')}" if pkg.version else "", pkg.category_title,
                 human_size(pkg.extracted_kb * 1024) if pkg.extracted_kb else "",
                 f"обновлено {pkg.updated.replace('/', '.')}" if pkg.updated else "",
                 f"{pkg.downloads:,}".replace(",", "\u2009") + " "
                 + plural(pkg.downloads, "загрузка", "загрузки", "загрузок").split(" ", 1)[1]
                 if pkg.downloads else "", pkg.license]
        for f in facts:
            if f:
                chips.append(label(f, ("nx-chip",)))
        box.append(chips)
        self.installed_label = label("", ("nx-dim", "caption"))
        box.append(self.installed_label)

        if pkg.description:
            box.append(label(pkg.description, ("heading",), wrap=True, selectable=True))
        if pkg.details and pkg.details != pkg.description:
            box.append(label(pkg.details, (), wrap=True, selectable=True))
        if pkg.changelog:
            exp = Gtk.Expander(label="Что нового")
            exp.add_css_class("heading")
            cl = label(pkg.changelog, ("nx-dim",), wrap=True, selectable=True)
            cl.set_margin_top(8)
            exp.set_child(cl)
            box.append(exp)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(box)
        tv.set_content(sw)
        self.set_child(tv)
        self.sync()

    def sync(self) -> None:
        while (c := self.actions.get_first_child()) is not None:
            self.actions.remove(c)
        view, pkg = self.view, self.pkg
        st, version = view.state(pkg)
        if pkg.url:
            self.actions.append(button(icon="web-browser-symbolic", css=("flat", "circular"),
                                       tooltip="Страница проекта",
                                       on_click=lambda _b: Gio.AppInfo.launch_default_for_uri(
                                           pkg.url, None)))
        if pkg.name in view.installed and st != BUSY:
            self.actions.append(button("Удалить", "user-trash-symbolic", ("nx-soft",),
                                       on_click=lambda _b: view.uninstall(pkg)))
        if st == INSTALLED:
            self.actions.append(button("Переустановить", "view-refresh-symbolic", ("nx-soft",),
                                       on_click=lambda _b: view.install(pkg)))
        else:
            self.actions.append(view.action_widget(pkg, compact=False))
        if st in (INSTALLED, UPDATE) and version:
            self.installed_label.set_text(f"На консоли версия {version}")
        elif st in (INSTALLED, UPDATE):
            self.installed_label.set_text("Установлено на консоли")
        else:
            self.installed_label.set_text("")
        self.installed_label.set_visible(bool(self.installed_label.get_text()))
