"""Главное окно: боковая навигация, статус подключения, страницы."""

from __future__ import annotations

import logging

from gi.repository import Adw, Gio, GLib, Gtk

from .. import APP_ID, APP_NAME, VERSION
from ..core.console import short_name
from ..core.paths import DATA_DIR, IS_WINDOWS, plural
from ..core.ftp_client import MODE_INSTALL
from ..core.session import STATE_LABELS, State
from ..core.transfers import JobStatus
from .connect_page import ConnectPage
from .context import AppContext
from .files_page import FilesPage
from .backup_page import BackupPage
from .homebrew_page import HomebrewPage
from .install_page import InstallPage
from .space_page import SpacePage
from .ultranx_page import UltraNXPage
from .mods_page import ModsPage
from .saves_page import SavesPage
from .transfers_page import TransfersPage
from .widgets import Clip, label

APP_ICON = DATA_DIR / "icons" / "io.github.nxdock.NXDock.svg"

# Ширина боковой панели: обычная (доля окна в этих пределах) и свёрнутая до значков.
SIDEBAR_MIN, SIDEBAR_MAX, SIDEBAR_FRACTION = 250, 280, 0.2
SIDEBAR_RAIL = 72
SIDEBAR_ANIM_MS = 260

# (ключ, название, иконка, группа в боковой панели)
log = logging.getLogger(__name__)

NAV = [
    ("connect", "Подключение", "insert-link-symbolic", ""),
    ("files", "Файлы", "folder-symbolic", "Консоль"),
    ("mods", "Моды и читы", "applications-games-symbolic", "Консоль"),
    ("saves", "Сохранения", "document-save-symbolic", "Консоль"),
    ("homebrew", "Homebrew", "application-x-executable-symbolic", "Консоль"),
    ("install", "Установка игр", "system-software-install-symbolic", "Консоль"),
    ("backup", "Резервная копия SD", "drive-harddisk-symbolic", "Обслуживание"),
    ("space", "Место на SD", "media-flash-symbolic", "Обслуживание"),
    ("ultranx", "Обновление Ultra NX", "software-update-available-symbolic", "Обслуживание"),
    ("transfers", "Передачи", "network-transmit-receive-symbolic", "Обслуживание"),
]

# Разделы, доступные в каждом режиме DBI. Без подключения показываем разделы режима SD.
SD_PAGES = {"connect", "files", "mods", "saves", "homebrew", "backup", "space", "ultranx",
            "transfers"}
INSTALL_PAGES = {"connect", "install"}


class _NavRow(Gtk.ListBoxRow):
    def __init__(self, key: str, title: str, icon: str, group: str = ""):
        super().__init__()
        self.key = key
        self.group = group
        self.title = title
        box = Gtk.Box()
        # Значок с точкой-счётчиком: в свёрнутой панели число не помещается.
        icon_wrap = Gtk.Overlay()
        icon_wrap.set_child(Gtk.Image.new_from_icon_name(icon))
        self.dot = Gtk.Box(halign=Gtk.Align.END, valign=Gtk.Align.START)
        self.dot.add_css_class("nx-badge-dot")
        self.dot.set_visible(False)
        icon_wrap.add_overlay(self.dot)
        box.append(icon_wrap)
        # Подпись и счётчик обрезаются краем свёрнутой панели, значок остаётся на месте.
        text = Gtk.Box(spacing=12, hexpand=True)
        text.add_css_class("nx-side-text")
        text.set_margin_start(12)
        lbl = label(title, ("nx-nav-label",))
        lbl.set_hexpand(True)
        text.append(lbl)
        self.badge = Gtk.Label()
        self.badge.add_css_class("nx-badge")
        self.badge.set_visible(False)
        text.append(self.badge)
        box.append(Clip(text))
        self.set_child(box)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, ctx: AppContext):
        super().__init__(application=app, title=APP_NAME)
        self.ctx = ctx
        ctx.window = self
        self.set_default_size(*self._initial_size())
        self.set_size_request(640, 520)

        self.toasts = Adw.ToastOverlay()
        self._toasts_by_id: dict[str, Adw.Toast] = {}
        self.split = Adw.OverlaySplitView(sidebar_width_fraction=SIDEBAR_FRACTION,
                                          min_sidebar_width=SIDEBAR_MIN,
                                          max_sidebar_width=SIDEBAR_MAX)
        self._rail = False
        self._rail_anim: Adw.TimedAnimation | None = None
        self.split.set_sidebar(self._build_sidebar())
        self.split.set_content(self._build_content())
        self.toasts.set_child(self.split)
        self.set_content(self.toasts)

        # Адаптивность в две ступени (в Adw активна только одна точка останова):
        #  ≤1050sp — панели и колонки перестраиваются вертикально;
        #  ≤760sp  — дополнительно сворачивается боковая панель.
        self._bp_medium = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 1050sp"))
        self._bp_small = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 760sp"))
        self.add_breakpoint(self._bp_medium)
        self.add_breakpoint(self._bp_small)
        self.connect("notify::current-breakpoint", lambda *_a: self._on_breakpoint())

        ctx.session.connect("state-changed", lambda *_a: self._sync_status())
        ctx.session.connect("mode-changed", lambda _s, mode: self.toast(
            "DBI в режиме установки игр" if mode == MODE_INSTALL else "DBI в режиме файлов SD-карты"))
        ctx.session.connect("error", lambda _s, msg: self.toast(msg, 5))
        ctx.transfers.connect("activity-changed", lambda *_a: self._sync_transfers())
        ctx.transfers.connect("job-finished", self._on_job_finished)
        ctx.transfers.connect("job-added", self._on_job_added)
        self._install_actions()
        GLib.timeout_add_seconds(2, self._ensure_titledb)
        self._sync_status()
        self._sync_transfers()
        if ctx.settings.sidebar_rail:
            self._set_rail(True, animate=False)
        self.show_page("connect")
        self.connect("close-request", self._on_close)

    @staticmethod
    def _initial_size() -> tuple[int, int]:
        """Стартовый размер: 1320×860, но не больше ~92% экрана (с учётом панелей GNOME)."""
        width, height = 1320, 860
        try:
            from gi.repository import Gdk
            monitors = Gdk.Display.get_default().get_monitors()
            if monitors.get_n_items():
                geo = monitors.get_item(0).get_geometry()
                width = min(width, int(geo.width * 0.92))
                height = min(height, int(geo.height * 0.88))
        except Exception:  # noqa: BLE001
            pass
        return max(width, 640), max(height, 520)

    # ================================================================ сайдбар
    def _build_sidebar(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.add_css_class("nx-sidebar")

        self.sidebar = box
        brand = Gtk.Box()
        brand.add_css_class("nx-brand")
        if APP_ICON.exists():
            logo = Gtk.Image.new_from_file(str(APP_ICON))
            logo.set_pixel_size(40)
            brand.append(logo)
        bt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        bt.add_css_class("nx-side-text")
        bt.set_margin_start(12)
        bt.append(label(APP_NAME, ("nx-brand-title",)))
        self.brand_sub = label("NINTENDO SWITCH", ("nx-brand-sub",))
        bt.append(self.brand_sub)
        brand.append(Clip(bt))
        box.append(brand)

        self.nav = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, valign=Gtk.Align.START)
        self.nav.add_css_class("nx-nav")
        self.nav_rows: dict[str, _NavRow] = {}
        self.group_rows: dict[str, Gtk.ListBoxRow] = {}
        for key, title, icon, group in NAV:
            if group and group not in self.group_rows:
                grow = Gtk.ListBoxRow(selectable=False, activatable=False, focusable=False)
                grow.add_css_class("nx-nav-group-row")
                grow.set_child(Clip(label(group.upper(), ("nx-nav-group", "nx-side-text"))))
                self.group_rows[group] = grow
                self.nav.append(grow)
            row = _NavRow(key, title, icon, group)
            self.nav_rows[key] = row
            self.nav.append(row)
        self.nav.connect("row-selected", self._on_nav)
        # Разделов много: на низких окнах список прокручивается, статус остаётся внизу.
        nav_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        nav_scroll.set_child(self.nav)
        box.append(nav_scroll)

        # Мини-прогресс передач
        self.mini = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.mini.set_margin_start(16)
        self.mini.set_margin_end(16)
        self.mini_label = label("", ("nx-dim", "caption"), ellipsize=True)
        self.mini_bar = Gtk.ProgressBar()
        self.mini_bar.add_css_class("nx-mini-progress")
        self.mini.append(self.mini_label)
        self.mini.append(self.mini_bar)
        self.mini.set_visible(False)
        box.append(self.mini)

        # Карточка статуса
        status = Gtk.Box()
        status.add_css_class("nx-status-card")
        self.dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.dot.add_css_class("nx-dot")
        status.append(self.dot)
        st = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        st.add_css_class("nx-side-text")
        st.set_margin_start(12)
        self.status_title = label("", ("nx-status-title",), ellipsize=True)
        self.status_sub = label("", ("nx-status-sub",), ellipsize=True)
        st.append(self.status_title)
        st.append(self.status_sub)
        status.append(Clip(st))
        self.status_card = status
        box.append(status)
        return box

    # ================================================================ контент
    def _build_content(self) -> Gtk.Widget:
        tv = Adw.ToolbarView()
        header = Adw.HeaderBar()
        # Широкое окно — свернуть панель до значков; узкое — показать её поверх страницы.
        self.sidebar_btn = Gtk.Button(icon_name="sidebar-show-symbolic",
                                      action_name="win.toggle-sidebar")
        header.pack_start(self.sidebar_btn)
        # Название страницы крупно показано на самой странице — в заголовке окна не повторяем.
        self.title_widget = Adw.WindowTitle(title="", subtitle="")
        header.set_title_widget(self.title_widget)

        menu = Gio.Menu()
        menu.append("Настройки", "win.preferences")
        menu.append("О программе", "win.about")
        mbtn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, primary=True,
                              tooltip_text="Меню")
        header.pack_end(mbtn)
        tv.add_top_bar(header)

        self.banner = Adw.Banner(title="Связь с консолью потеряна — переподключаемся…",
                                 revealed=False)
        tv.add_top_bar(self.banner)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               transition_duration=220)
        self.connect_page = ConnectPage(self.ctx)
        self.files_page = FilesPage(self.ctx)
        self.mods_page = ModsPage(self.ctx)
        self.saves_page = SavesPage(self.ctx)
        self.transfers_page = TransfersPage(self.ctx)
        self.install_page = InstallPage(self.ctx)
        self.homebrew_page = HomebrewPage(self.ctx)
        self.backup_page = BackupPage(self.ctx)
        self.space_page = SpacePage(self.ctx)
        self.ultranx_page = UltraNXPage(self.ctx)
        for key, page in (("connect", self.connect_page), ("files", self.files_page),
                          ("mods", self.mods_page), ("saves", self.saves_page),
                          ("transfers", self.transfers_page), ("install", self.install_page),
                          ("homebrew", self.homebrew_page), ("backup", self.backup_page),
                          ("space", self.space_page), ("ultranx", self.ultranx_page)):
            self.stack.add_named(page, key)
        tv.set_content(self.stack)
        return tv

    def _on_breakpoint(self) -> None:
        bp = self.get_current_breakpoint()
        narrow = bp is not None
        small = bp is self._bp_small
        if small:
            # Поверх страницы панель всегда полная: свёрнутая там не нужна.
            self._apply_rail_width(None)
            self._set_rail_class(False)
        self.split.set_collapsed(small)
        self.split.set_show_sidebar(not small)
        if not small and self.ctx.settings.sidebar_rail:
            self._set_rail(True, animate=False)
        self._sync_sidebar_btn()
        self.files_page.apply_narrow(narrow)
        self.connect_page.apply_narrow(narrow)

    # ================================================================ свёрнутая панель
    def _toggle_sidebar(self) -> None:
        if self.split.get_collapsed():
            self.split.set_show_sidebar(not self.split.get_show_sidebar())
            return
        rail = not self._rail
        self.ctx.settings.sidebar_rail = rail
        self.ctx.settings.save()
        self._set_rail(rail)

    def _full_width(self) -> float:
        width = self.split.get_width() or self.get_width()
        return min(max(width * SIDEBAR_FRACTION, SIDEBAR_MIN), SIDEBAR_MAX)

    def _apply_rail_width(self, width: float | None) -> None:
        """Зафиксировать ширину панели; None — вернуть обычную (доля окна)."""
        if width is None:
            self.split.set_min_sidebar_width(SIDEBAR_MIN)
            self.split.set_max_sidebar_width(SIDEBAR_MAX)
        else:
            self.split.set_min_sidebar_width(width)
            self.split.set_max_sidebar_width(width)

    def _set_rail_class(self, rail: bool) -> None:
        if rail:
            self.sidebar.add_css_class("rail")
        else:
            self.sidebar.remove_css_class("rail")
        for row in self.nav_rows.values():
            row.set_tooltip_text(row.title if rail else None)
        self._sync_status_tooltip()

    def _sync_status_tooltip(self) -> None:
        text = f"{self.status_title.get_text()}\n{self.status_sub.get_text()}".strip()
        self.status_card.set_tooltip_text(text if self._rail else None)

    def _set_rail(self, rail: bool, animate: bool = True) -> None:
        if self._rail_anim is not None:
            self._rail_anim.skip()
            self._rail_anim = None
        self._rail = rail
        # Подписи гаснут сразу при сворачивании и проявляются сразу при разворачивании.
        self._set_rail_class(rail)
        self._sync_sidebar_btn()
        self._sync_transfers()
        fixed = self.split.get_min_sidebar_width() == self.split.get_max_sidebar_width()
        start = self.split.get_min_sidebar_width() if fixed else self._full_width()
        end = SIDEBAR_RAIL if rail else self._full_width()
        if not animate or not self.get_mapped():
            self._apply_rail_width(SIDEBAR_RAIL if rail else None)
            return
        target = Adw.CallbackAnimationTarget.new(self._apply_rail_width)
        anim = Adw.TimedAnimation.new(self.split, start, end, SIDEBAR_ANIM_MS, target)
        anim.set_easing(Adw.Easing.EASE_OUT_CUBIC)

        def done(_a) -> None:
            if self._rail_anim is anim:
                self._rail_anim = None
            if not self._rail:
                self._apply_rail_width(None)  # снова доля ширины окна

        anim.connect("done", done)
        self._rail_anim = anim
        anim.play()

    def _sync_sidebar_btn(self) -> None:
        if self.split.get_collapsed():
            self.sidebar_btn.set_tooltip_text("Показать панель (F9)")
        else:
            self.sidebar_btn.set_tooltip_text("Развернуть панель (F9)" if self._rail
                                              else "Свернуть панель (F9)")

    # ================================================================ навигация
    def show_page(self, key: str) -> None:
        row = self.nav_rows.get(key)
        if row is not None and self.nav.get_selected_row() is not row:
            self.nav.select_row(row)
        else:
            self._activate_page(key)

    def _on_nav(self, _lb: Gtk.ListBox, row: _NavRow | None) -> None:
        if isinstance(row, _NavRow):
            self._activate_page(row.key)

    def _activate_page(self, key: str) -> None:
        self.stack.set_visible_child_name(key)
        self._sync_transfers()
        if self.split.get_collapsed():
            self.split.set_show_sidebar(False)
        page = self.stack.get_visible_child()
        if hasattr(page, "on_shown"):
            page.on_shown()

    # ================================================================ статус
    def _sync_status(self) -> None:
        st = State(self.ctx.session.state)
        for c in ("connected", "busy", "offline"):
            self.dot.remove_css_class(c)
        self.dot.add_css_class({State.CONNECTED: "connected", State.CONNECTING: "busy",
                                State.RECONNECTING: "busy", State.WAITING: "busy"}.get(st, "offline"))
        self.status_title.set_text(STATE_LABELS[st])
        self.status_sub.set_text(self.ctx.session.address)
        self._sync_status_tooltip()
        model = short_name(self.ctx.settings.console_model)
        self.brand_sub.set_text(f"{model} · USB" if self.ctx.session.is_usb
                                else f"{model} · WI-FI")

        # Без подключения страницы сами показывают заглушку с кнопкой, баннер — только при обрыве.
        self.banner.set_revealed(st == State.RECONNECTING)
        self._sync_mode()

    def _sync_mode(self) -> None:
        """Показать только разделы текущего режима DBI."""
        session = self.ctx.session
        install = session.mode == MODE_INSTALL and session.state in (State.CONNECTED,
                                                                       State.RECONNECTING)
        allowed = INSTALL_PAGES if install else SD_PAGES
        if not install and session.install_ready:
            allowed = SD_PAGES | {"install"}  # по USB DBI даёт и SD-карту, и установку сразу
        for key, row in self.nav_rows.items():
            row.set_visible(key in allowed)
        for group, grow in self.group_rows.items():
            grow.set_visible(any(r.get_visible() for r in self.nav_rows.values()
                                 if r.group == group))
        current = self.stack.get_visible_child_name()
        was_install = getattr(self, "_install_mode", False)
        entered_install = install and not was_install
        left_install = was_install and not install and session.state == State.CONNECTED
        self._install_mode = install
        if entered_install or left_install or current not in allowed:
            # В режиме установки делать больше нечего — сразу открываем установку;
            # вернулись к SD-карте — открываем файлы.
            self.show_page("install" if install else ("files" if left_install else "connect"))
        self._sync_transfers()

    def _sync_transfers(self) -> None:
        active = self.ctx.transfers.active_jobs()
        # Счётчик — на видимом разделе передач (в режиме установки это «Установка игр»).
        target = "transfers" if self.nav_rows["transfers"].get_visible() else "install"
        for key in ("transfers", "install"):
            row = self.nav_rows[key]
            shown = bool(active) and key == target
            row.badge.set_visible(shown)
            row.badge.set_text(str(len(active)))
            row.dot.set_visible(shown and self._rail)
        if active:
            if not getattr(self, "_mini_timer", 0):
                self._mini_timer = GLib.timeout_add(300, self._tick_mini)
            self._tick_mini()
        else:
            self.mini.set_visible(False)

    def _tick_mini(self) -> bool:
        active = self.ctx.transfers.active_jobs()
        if not active:
            self.mini.set_visible(False)
            self._mini_timer = 0
            return GLib.SOURCE_REMOVE
        total = sum(j.total_bytes for j in active)
        done = sum(j.done_bytes for j in active)
        running = next((j for j in active if j.status == JobStatus.RUNNING), active[0])
        self.mini.set_visible(not self._rail and
                              self.stack.get_visible_child_name() not in ("transfers", "install"))
        self.mini_bar.set_fraction(done / total if total else 0)
        self.mini_label.set_text(f"{running.title} · {int(running.fraction * 100)}%")
        return GLib.SOURCE_CONTINUE

    def _on_job_added(self, _m, _job) -> None:
        self._sync_transfers()

    def _on_job_finished(self, _m, job) -> None:
        if job.on_finished:
            return  # у задачи свой обработчик результата
        page = "transfers" if self.nav_rows["transfers"].get_visible() else "install"
        # Статус и так виден в списке передач — уведомляем, только если окно не перед глазами.
        if self.stack.get_visible_child_name() == page and self.is_active():
            return
        if job.status == JobStatus.DONE:
            self.toast(f"Готово: {job.title}", page=page, notif_id=f"job-{id(job)}")
        elif job.status == JobStatus.FAILED:
            self.toast(f"Ошибка: {job.title}", page=page, notif_id=f"job-{id(job)}")

    def _ensure_titledb(self) -> bool:
        """Первый запуск: базы игр ещё нет — скачиваем её в фоне (названия и обложки)."""
        db = self.ctx.titledb
        if not db.needs_download:
            return False
        from ..core.tasks import run_async
        self.toast("Загружаем базу игр (около 26 МБ), чтобы показывать названия и обложки…",
                   notif_id="titledb")

        def done(count: int) -> None:
            self.toast(f"База игр загружена: {plural(count, 'игра', 'игры', 'игр')}", notif_id="titledb")
            self.on_titledb_changed()

        def fail(exc: BaseException) -> None:
            log.warning("База игр не загрузилась: %s", exc)
            self.toast("Не удалось загрузить базу игр. Попробуем при следующем запуске или "
                       "обновите её в настройках.", notif_id="titledb")

        run_async(lambda: db.update_from_url(self.ctx.settings.titledb_url), done, fail)
        return False

    def on_titledb_changed(self) -> None:
        self.mods_page.reload()
        self.saves_page.reload()

    # ================================================================ сервисное
    def toast(self, text: str, timeout: int = 3, page: str = "", notif_id: str = "status") -> None:
        """Сообщение — системным уведомлением Ubuntu (внутри окна всплывашек нет).

        Одинаковый notif_id заменяет предыдущее уведомление, чтобы они не копились.
        timeout оставлен для совместимости вызовов: время показа решает GNOME.
        """
        app = self.get_application()
        if app is None:
            return
        if IS_WINDOWS:
            # Уведомления GLib на Windows — старые подсказки из трея без кнопок:
            # там сообщение показывается внутри окна.
            self._window_toast(text, timeout, page, notif_id)
            return
        n = Gio.Notification.new(APP_NAME)
        n.set_body(text)
        n.set_icon(Gio.ThemedIcon.new(APP_ID))
        n.set_default_action(Gio.Action.print_detailed_name("app.show-page", GLib.Variant("s", page)))
        app.send_notification(notif_id, n)

    def _window_toast(self, text: str, timeout: int, page: str, notif_id: str) -> None:
        old = self._toasts_by_id.pop(notif_id, None)
        if old is not None:
            old.dismiss()
        toast = Adw.Toast(title=GLib.markup_escape_text(text), timeout=max(timeout, 3))
        if page and page != self.stack.get_visible_child_name():
            toast.set_button_label("Открыть")
            toast.set_action_name("app.show-page")
            toast.set_action_target_value(GLib.Variant("s", page))
        toast.connect("dismissed", lambda t: self._toasts_by_id.get(notif_id) is t
                      and self._toasts_by_id.pop(notif_id, None))
        self._toasts_by_id[notif_id] = toast
        self.toasts.add_toast(toast)

    def _install_actions(self) -> None:
        app = self.get_application()
        if app is not None and app.lookup_action("show-page") is None:
            # Клик по уведомлению: поднять окно и открыть нужный раздел.
            show = Gio.SimpleAction.new("show-page", GLib.VariantType.new("s"))
            show.connect("activate", lambda _a, v: self._from_notification(v.get_string()))
            app.add_action(show)
        for name, cb in (("preferences", self._show_prefs), ("about", self._show_about),
                         ("toggle-sidebar", self._toggle_sidebar)):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_a, cb=cb: cb())
            self.add_action(a)
        app = self.get_application()
        if app is not None:
            app.set_accels_for_action("win.preferences", ["<Control>comma"])
            app.set_accels_for_action("win.toggle-sidebar", ["F9"])

    def _from_notification(self, page: str) -> None:
        if page and page in self.nav_rows and self.nav_rows[page].get_visible():
            self.show_page(page)
        self.present()

    def _show_prefs(self, page: str = "") -> None:
        from .preferences import PreferencesDialog
        dialog = PreferencesDialog(self.ctx)
        if page:
            dialog.set_visible_page_name(page)
        dialog.present(self)

    def sync_console(self) -> None:
        """Модель или цвет консоли изменены в настройках."""
        self.connect_page.sync_console()
        self._sync_status()

    def _show_about(self) -> None:
        about = Adw.AboutDialog(
            application_name=APP_NAME, version=VERSION,
            application_icon="io.github.nxdock.NXDock",
            developer_name="mavlitov98",
            developers=["mavlitov98 https://github.com/mavlitov98"],
            website="https://github.com/mavlitov98/nx-dock",
            issue_url="https://github.com/mavlitov98/nx-dock/issues",
            comments="Менеджер Nintendo Switch через DBI по Wi-Fi или USB-кабелю: файлы, моды "
                     "и читы, сохранения, homebrew, установка игр, резервные копии SD "
                     "и обновление Ultra NX.",
            license_type=Gtk.License.MIT_X11,
        )
        about.add_credit_section("База игр", ["blawar/titledb https://github.com/blawar/titledb"])
        about.add_credit_section("Сборка", ["Ultra NX https://github.com/Ultra-NX/UltraNX"])
        about.present(self)

    def _on_close(self, _w) -> bool:
        active = self.ctx.transfers.active_jobs()
        if not active:
            self.ctx.settings.save()
            return False

        def quit_anyway() -> None:
            self.ctx.transfers.cancel_all()
            self.ctx.settings.save()
            self.destroy()

        from .widgets import confirm
        confirm(self, "Прервать передачи?",
                f"Идёт передача файлов ({len(active)}). При закрытии она будет прервана.",
                "Закрыть", quit_anyway)
        return True

