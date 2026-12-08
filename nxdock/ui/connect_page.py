"""Главная страница: подключение к консоли и быстрые действия."""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from ..core import discovery
from ..core.paths import DATA_DIR, USB_SUPPORTED
from ..core.tasks import run_async
from ..core.ftp_client import MODE_INSTALL
from ..core.session import State
from .context import AppContext
from ..core.console import MODELS
from .console_art import ConsoleArt
from .widgets import button, icon_bubble, label, scrolled

APP_ICON = DATA_DIR / "icons" / "io.github.nxdock.NXDock.svg"


class ConnectPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        # Компактно: при стандартном размере окна страница помещается без прокрутки.
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for side in ("start", "end"):
            getattr(content, f"set_margin_{side}")(24)
        content.set_margin_top(12)
        content.set_margin_bottom(20)

        content.append(self._build_hero())

        # Карточки одной высоты: «Как подключиться» тянется вровень с формой.
        self.columns = Gtk.Box(spacing=18, homogeneous=True, valign=Gtk.Align.START)
        self.columns.append(self._build_form())
        self.columns.append(self._build_help())
        content.append(self.columns)

        self.append(scrolled(content))
        ctx.session.connect("state-changed", lambda *_a: self._sync_state())
        self._sync_state()

    # ------------------------------------------------------------ hero
    def _build_hero(self) -> Gtk.Widget:
        hero = Gtk.Box(spacing=24)
        hero.add_css_class("nx-hero")
        hero.add_css_class("compact")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, hexpand=True,
                       valign=Gtk.Align.CENTER)
        self.hero_model = label("NINTENDO SWITCH", ("nx-brand-sub",))
        text.append(self.hero_model)
        self.hero_title = label("Подключите консоль", ("nx-hero-title",), wrap=True)
        text.append(self.hero_title)
        self.hero_sub = label("", ("nx-hero-sub",), wrap=True)
        text.append(self.hero_sub)

        # Статус и адрес уже показаны в боковой панели — здесь только корень SD.
        self.chip_root = label("", ("nx-chip", "accent"))
        self.chip_root.set_halign(Gtk.Align.START)
        self.chip_root.set_margin_top(6)
        text.append(self.chip_root)
        hero.append(text)

        # Справа — нарисованная консоль выбранной модели, иначе значок приложения.
        # Нажатие открывает настройки, где выбираются модель и цвет.
        self.hero_art = Gtk.Stack(valign=Gtk.Align.CENTER)
        self.hero_art.set_tooltip_text("Выбрать модель и цвет консоли")
        self.hero_art.set_cursor_from_name("pointer")
        if APP_ICON.exists():
            icon = Gtk.Image.new_from_file(str(APP_ICON))
            icon.set_pixel_size(112)
            self.hero_art.add_named(icon, "icon")
        self.console_art = ConsoleArt(232, 104)
        self.hero_art.add_named(self.console_art, "console")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self.ctx.open_preferences("console"))
        self.hero_art.add_controller(click)
        hero.append(self.hero_art)
        self.sync_console()
        return hero

    def sync_console(self) -> None:
        s = self.ctx.settings
        self.hero_model.set_text(MODELS.get(s.console_model, "").upper() if s.console_model
                                 else "NINTENDO SWITCH")
        if s.console_model:
            self.console_art.set_console(s.console_model, s.joycon_left, s.joycon_right,
                                         s.lite_color)
            self.hero_art.set_visible_child_name("console")
        elif self.hero_art.get_child_by_name("icon"):
            self.hero_art.set_visible_child_name("icon")

    # ------------------------------------------------------------ форма
    def _build_form(self) -> Gtk.Widget:
        s = self.ctx.settings
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        card.add_css_class("nx-card")
        head = Gtk.Box(spacing=12)
        head.append(icon_bubble("network-wired-symbolic"))
        ht = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        ht.append(label("Параметры подключения", ("nx-pane-title",)))
        self.form_hint = label("", ("nx-dim", "caption"), wrap=True)
        ht.append(self.form_hint)
        head.append(ht)
        card.append(head)

        # Способ подключения: Wi-Fi (FTP-сервер DBI) или кабель (MTP-соединение DBI).
        self.transport = Adw.ToggleGroup(homogeneous=True)
        self.transport.add_css_class("round")
        for name, text, icon in (("ftp", "Wi-Fi (FTP)", "network-wireless-symbolic"),
                                 ("usb", "USB-кабель (MTP)", "drive-harddisk-usb-symbolic")):
            self.transport.add(Adw.Toggle(name=name, tooltip=text, icon_name=icon))
        self.transport.set_active_name("usb" if s.transport == "usb" else "ftp")
        self.transport.connect("notify::active-name", lambda *_a: self._on_transport())
        self.transport.set_valign(Gtk.Align.CENTER)
        ht.set_hexpand(True)
        head.append(self.transport)
        self.transport.set_visible(USB_SUPPORTED)

        self.usb_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.usb_list.add_css_class("boxed-list")
        self.usb_row = Adw.ActionRow(title="Switch по USB-кабелю")
        self.usb_row.add_prefix(Gtk.Image(icon_name="drive-harddisk-usb-symbolic"))
        self.usb_list.append(self.usb_row)
        card.append(self.usb_list)

        group = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        group.add_css_class("boxed-list")
        group.add_css_class("nx-form")

        self.host_row = Adw.EntryRow(title="IP-адрес консоли", text=s.host)
        self.host_row.connect("entry-activated", lambda *_a: self._connect())
        self.find_btn = button(icon="system-search-symbolic", css=("flat",),
                               tooltip="Найти консоль в сети",
                               on_click=lambda _b: self._discover())
        self.find_btn.set_valign(Gtk.Align.CENTER)
        self.find_spinner = Adw.Spinner(visible=False)
        self.host_row.add_suffix(self.find_spinner)
        self.host_row.add_suffix(self.find_btn)
        self.found_popover = Gtk.Popover(has_arrow=True)
        self.found_popover.set_parent(self.find_btn)
        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title("Порт")
        self.port_row.set_subtitle("Обычно 5000 — DBI показывает его рядом с адресом")
        self.port_row.set_value(s.port)
        self.user_row = Adw.EntryRow(title="Логин (необязательно)", text=s.username)
        self.pass_row = Adw.PasswordEntryRow(title="Пароль (необязательно)", text=s.password)
        self.pass_row.connect("entry-activated", lambda *_a: self._connect())
        for r in (self.host_row, self.port_row, self.user_row, self.pass_row):
            group.append(r)
        self.ftp_group = group
        card.append(group)

        opts = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        opts.add_css_class("boxed-list")
        self.remember_row = Adw.SwitchRow(title="Запомнить пароль", active=s.remember_password)
        self.auto_row = Adw.SwitchRow(title="Подключаться при запуске", active=s.auto_connect)
        self.reconnect_row = Adw.SwitchRow(title="Автоматически восстанавливать соединение",
                                           active=s.auto_reconnect)
        for r in (self.remember_row, self.auto_row, self.reconnect_row):
            opts.append(r)
            r.connect("notify::active", lambda *_a: self._save_form())
        card.append(opts)

        self.recent_box = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4,
                                      column_spacing=6, row_spacing=6)
        self.recent_title = label("Недавние", ("nx-dim", "caption"))
        card.append(self.recent_title)
        card.append(self.recent_box)
        self._fill_recent()

        self.connect_btn = button("Подключиться", "insert-link-symbolic", ("nx-primary",),
                                  on_click=lambda _b: self._toggle_connection())
        self.connect_btn.set_margin_top(4)
        card.append(self.connect_btn)
        self._sync_transport()
        return card

    # ------------------------------------------------------------ способ подключения
    @property
    def _usb(self) -> bool:
        return self.ctx.settings.transport == "usb"

    def _on_transport(self) -> None:
        name = self.transport.get_active_name() or "ftp"
        if name == self.ctx.settings.transport:
            return
        session = self.ctx.session
        was_active = session.state != State.DISCONNECTED
        if was_active:
            session.close_connection()
        self.ctx.settings.transport = name
        self.ctx.settings.save()
        self.ctx.transfers.invalidate_connection()
        self._sync_transport()
        self._sync_state()
        if was_active or name == "usb":
            self._connect(quiet=True)  # по кабелю — сразу ищем консоль

    def _sync_transport(self) -> None:
        usb = self._usb
        self.ftp_group.set_visible(not usb)
        self.usb_list.set_visible(usb)
        if usb:
            self.recent_title.set_visible(False)
            self.recent_box.set_visible(False)
        else:
            self._fill_recent()
        self.form_hint.set_text("В DBI выберите «Запустить\u00a0MTP-\u2060соединение» и подключите кабель" if usb
                                else "Адрес показан на экране DBI после запуска FTP")
        self.remember_row.set_visible(not usb)
        if hasattr(self, "help_stack"):
            self.help_stack.set_visible_child_name("usb" if usb else "ftp")
        self._sync_usb_row()

    def _sync_usb_row(self) -> None:
        session = self.ctx.session
        if session.state == State.CONNECTED and session.is_usb:
            self.usb_row.set_subtitle(f"Подключено: {session.usb_name or 'консоль'}")
        elif session.state in (State.WAITING, State.RECONNECTING) and session.is_usb:
            self.usb_row.set_subtitle("Ждём консоль…")
        else:
            self.usb_row.set_subtitle("Консоль найдётся сама, адрес вводить не нужно")

    def _fill_recent(self) -> None:
        while (child := self.recent_box.get_first_child()) is not None:
            self.recent_box.remove(child)
        if self._usb:
            self.recent_title.set_visible(False)
            self.recent_box.set_visible(False)
            return
        current = f"{self.ctx.settings.host}:{self.ctx.settings.port}"
        hosts = [h for h in self.ctx.settings.recent_hosts if h != current]
        self.recent_title.set_visible(bool(hosts))
        self.recent_box.set_visible(bool(hosts))
        for h in hosts:
            b = button(h, css=("nx-soft", "pill"), on_click=lambda _b, h=h: self._use_recent(h))
            self.recent_box.append(b)

    def _use_recent(self, entry: str) -> None:
        host, _, port = entry.rpartition(":")
        self.host_row.set_text(host)
        try:
            self.port_row.set_value(int(port))
        except ValueError:
            pass

    def _save_form(self) -> None:
        s = self.ctx.settings
        s.host = self.host_row.get_text().strip()
        s.port = int(self.port_row.get_value())
        s.username = self.user_row.get_text().strip()
        s.password = self.pass_row.get_text()
        s.remember_password = self.remember_row.get_active()
        s.auto_connect = self.auto_row.get_active()
        s.auto_reconnect = self.reconnect_row.get_active()
        s.save()

    # ------------------------------------------------------------ поиск в сети
    def _discover(self) -> None:
        ports = list(dict.fromkeys([int(self.port_row.get_value()), 5000]))
        self.find_btn.set_visible(False)
        self.find_spinner.set_visible(True)

        def done(found: list[discovery.Found]) -> None:
            self.find_btn.set_visible(True)
            self.find_spinner.set_visible(False)
            if not found:
                self.ctx.toast("Консоль не найдена. Запустите в DBI «Запустить\u00a0FTP-\u2060сервер» и проверьте, "
                               "что Switch и ПК в одной сети", 6)
            elif len(found) == 1:
                self._use_found(found[0])
            else:
                self._show_found(found)

        def fail(exc: BaseException) -> None:
            self.find_btn.set_visible(True)
            self.find_spinner.set_visible(False)
            self.ctx.toast(f"Поиск не удался: {exc}")

        run_async(lambda: discovery.scan(ports), done, fail)

    def _use_found(self, f: "discovery.Found") -> None:
        self.found_popover.popdown()
        self.host_row.set_text(f.host)
        self.port_row.set_value(f.port)
        self._save_form()
        self.ctx.toast(f"Найдена консоль: {f.host}:{f.port}" + (" (DBI)" if f.is_dbi else ""))

    def _show_found(self, found: list["discovery.Found"]) -> None:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(6)
        box.append(label("Найдено несколько FTP-серверов", ("heading",)))
        for f in found:
            b = Gtk.Button()
            b.add_css_class("flat")
            t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            t.append(label(f"{f.host}:{f.port}", ("nx-mono",)))
            t.append(label(f.banner[:48] or "FTP-сервер", ("nx-dim", "caption")))
            b.set_child(t)
            b.connect("clicked", lambda _b, f=f: self._use_found(f))
            box.append(b)
        self.found_popover.set_child(box)
        self.found_popover.popup()

    # ------------------------------------------------------------ инструкция
    def _build_help(self) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        card.add_css_class("nx-card")
        head = Gtk.Box(spacing=12)
        head.append(icon_bubble("dialog-information-symbolic", "yellow"))
        ht = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        ht.append(label("Как подключиться", ("nx-pane-title",)))
        ht.append(label("Около минуты на первую настройку", ("nx-dim", "caption")))
        head.append(ht)
        card.append(head)
        self.help_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                    vhomogeneous=False, interpolate_size=True)
        usb_steps = [
            ("Запустите DBI на консоли",
             "Через Homebrew Menu (Album или удержание R при запуске игры)."),
            ("Выберите «Запустить\u00a0MTP-\u2060соединение»",
             "Консоль станет видна компьютеру как USB-устройство."),
            ("Подключите Switch к компьютеру кабелем USB-C",
             "Лучше кабель с передачей данных и порт USB 3.0 — так быстрее всего."),
            ("NX Dock подключится сам",
             "Доступны и SD-карта, и установка игр одновременно. Не закрывайте DBI "
             "во время работы."),
        ]
        self.help_stack.add_named(self._steps_box(usb_steps, "Если консоль не находится, "
                                                  "попробуйте другой кабель или порт: "
                                                  "часть кабелей только заряжает."), "usb")
        steps = [
            ("Подключите Switch и компьютер к одной Wi-Fi сети",
             "Лучше использовать диапазон 5 ГГц — передача будет заметно быстрее."),
            ("Запустите DBI на консоли",
             "Через Homebrew Menu (Album или удержание R при запуске игры)."),
            ("Выберите «Запустить\u00a0FTP-\u2060сервер»",
             "DBI покажет адрес вида 192.168.1.23 и порт (обычно 5000)."),
            ("Нажмите кнопку поиска в поле адреса",
             "NX Dock сам найдёт консоль в сети, адрес можно ввести и вручную. "
             "Не закрывайте DBI и не переводите консоль в сон во время работы."),
        ]
        self.help_stack.add_named(self._steps_box(
            steps, "Совет: если консоль не отвечает, проверьте, что DBI не ушёл в фон, "
                   "и что брандмауэр не блокирует пассивный режим FTP."), "ftp")
        self.help_stack.set_visible_child_name("usb" if self._usb else "ftp")
        card.append(self.help_stack)
        return card

    @staticmethod
    def _steps_box(steps: list[tuple[str, str]], tip_text: str) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.add_css_class("nx-steps")
        for i, (title, sub) in enumerate(steps, 1):
            row = Gtk.Box(spacing=12)
            num = Gtk.Label(label=str(i), valign=Gtk.Align.START)
            num.add_css_class("nx-step-num")
            row.append(num)
            t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            t.append(label(title, ("heading",), wrap=True))
            t.append(label(sub, ("nx-dim", "caption"), wrap=True))
            row.append(t)
            box.append(row)
        outer.append(box)
        outer.append(label(tip_text, ("nx-dim", "caption"), wrap=True))
        return outer

    # ------------------------------------------------------------ состояние
    def _toggle_connection(self) -> None:
        if self.ctx.session.state in (State.CONNECTED, State.RECONNECTING, State.WAITING):
            self.ctx.session.close_connection()
        else:
            self._connect()

    def _connect(self, quiet: bool = False) -> None:
        self._save_form()
        if not self._usb and not self.ctx.settings.host:
            self.ctx.toast("Введите IP-адрес консоли")
            self.host_row.grab_focus()
            return
        self.ctx.transfers.invalidate_connection()
        self.ctx.session.open_connection(lambda ok: ok and self._on_connected(), quiet)

    def _on_connected(self) -> None:
        self._fill_recent()

    def _sync_state(self) -> None:
        st = self.ctx.session.state
        s = self.ctx.settings
        busy = st in (State.CONNECTING, State.RECONNECTING)
        connected = st == State.CONNECTED
        for btn in (self.connect_btn,):
            content = btn.get_child()
            if st == State.WAITING:
                content.set_label("Не ждать")
                content.set_icon_name("media-playback-stop-symbolic")
                btn.remove_css_class("nx-primary")
                btn.add_css_class("nx-soft")
            elif connected or st == State.RECONNECTING:
                content.set_label("Отключиться")
                content.set_icon_name("network-offline-symbolic")
                btn.remove_css_class("nx-primary")
                btn.add_css_class("nx-soft")
            else:
                content.set_label("Подключение…" if busy else "Подключиться")
                content.set_icon_name("insert-link-symbolic")
                btn.add_css_class("nx-primary")
                btn.remove_css_class("nx-soft")
            btn.set_sensitive(st != State.CONNECTING)

        install = self.ctx.session.mode == MODE_INSTALL
        self.chip_root.set_visible(connected)
        if self.ctx.session.is_usb:
            self.chip_root.set_text("Кабель USB · SD-карта и установка игр"
                                    if self.ctx.session.install_root else "Кабель USB · SD-карта")
        else:
            self.chip_root.set_text("Установка игр" if install else "Просмотр SD-карты")
        self._fill_recent()

        if connected and install:
            self.hero_title.set_text("Готово к установке игр")
            self.hero_sub.set_text("")
        elif connected:
            self.hero_title.set_text("Консоль на связи")
            self.hero_sub.set_text("")
        elif st == State.RECONNECTING:
            self.hero_title.set_text("Восстанавливаем связь…")
            self.hero_sub.set_text("Соединение прервалось. Проверьте, что DBI всё ещё запущен — "
                                   "переподключение произойдёт автоматически.")
        elif st == State.WAITING:
            self.hero_title.set_text("Ждём консоль…")
            self.hero_sub.set_text(
                "Подключите кабель и выберите в DBI «Запустить\u00a0MTP-\u2060соединение» — NX Dock подключится сам."
                if self._usb else
                f"Запустите FTP-сервер в DBI — NX Dock подключится к {s.host}:{s.port} сам, "
                "как только консоль ответит.")
        elif st == State.CONNECTING:
            self.hero_title.set_text("Подключаемся…")
            self.hero_sub.set_text(f"Устанавливаем соединение: {self.ctx.session.address}")
        else:
            self.hero_title.set_text("Подключите консоль")
            self.hero_sub.set_text("Запустите FTP-сервер в DBI и введите адрес консоли, "
                                   "чтобы управлять SD-картой, модами и сохранениями.")
        self.hero_sub.set_visible(bool(self.hero_sub.get_text()))
        for w in (self.host_row, self.port_row, self.user_row, self.pass_row):
            w.set_sensitive(not connected and not busy)
        self._sync_usb_row()

    def apply_narrow(self, narrow: bool) -> None:
        self.columns.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)
        if hasattr(self, "hero_art"):
            self.hero_art.set_visible(not narrow)

    def autoconnect(self) -> None:
        if self.ctx.settings.auto_connect and (self.ctx.settings.host or self._usb):
            # Тихо: если DBI ещё не запущен, просто ждём консоль без сообщений об ошибке.
            GLib.timeout_add(400, lambda: (self._connect(quiet=True), False)[1])
