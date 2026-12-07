"""Менеджер модов Atmosphere: сетка игр и страница игры."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from ..core.ftp_client import friendly_error
from ..core.mods import ModTitle, dir_size, list_mod_titles
from ..core.paths import human_size, rjoin, rnorm
from .context import AppContext
from .file_pane import RemotePane
from .cheats_view import CheatsView
from .mod_actions import ModActions
from .widgets import (TAG_COLORS, Clip, GameCover, button, choose_files, choose_folder,
                      disconnected_status, label, open_local_folder, tag)

CARD_W = 184


class _HeightStrut(Clip):
    """Невидимая распорка нулевой ширины высотой со свой виджет."""

    def __init__(self, child: Gtk.Widget):
        super().__init__(child)
        child.set_opacity(0)
        self.set_can_target(False)
        self.set_can_focus(False)
        self.set_focusable(False)

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 0, 0, -1, -1
        return self.child.measure(orientation, -1)


class GameCard(Gtk.FlowBoxChild):
    def __init__(self, ctx: AppContext, title: ModTitle, actions: ModActions):
        super().__init__()
        self.title = title
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("nx-game-card")
        if not title.enabled:
            card.add_css_class("disabled")
        card.set_size_request(CARD_W, -1)
        card.set_overflow(Gtk.Overflow.HIDDEN)
        card.append(GameCover(ctx, title.title_id if title.is_known else "", title.name,
                              CARD_W, CARD_W))
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ("top", "bottom", "start", "end"):
            getattr(info, f"set_margin_{side}")(12)
        name = label(title.name, ("nx-game-name",), wrap=True)
        name.set_lines(2)
        name.set_ellipsize(3)  # END
        name.set_max_width_chars(18)
        info.append(name)
        info.append(label(title.title_id, ("nx-game-id",)))
        bottom = Gtk.Box(spacing=6)
        tags = Gtk.Box(spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        if title.is_system:
            shown = ["Модуль"]
        else:
            shown = ([] if title.enabled else ["Отключён"]) + title.tags
        # Сколько меток влезает: с переключателем — одна. Иначе широкая карточка растягивает
        # все карточки сетки (она одинаковой ширины) и колонок становится меньше.
        for t in shown[:1 if title.has_toggle else 2]:
            tags.append(tag(t, TAG_COLORS.get(t, "green" if t == "Модуль" else "")))
        bottom.append(tags)
        if title.has_toggle:
            # Переключатель прямо на карточке: мод отключается без удаления файлов.
            sw = Gtk.Switch(active=title.enabled, valign=Gtk.Align.CENTER)
            sw.set_tooltip_text("Мод включён — выключите, чтобы временно отключить без удаления"
                                if title.enabled else "Мод отключён — включите, чтобы вернуть")

            def on_state(switch: Gtk.Switch, state: bool) -> bool:
                switch.set_sensitive(False)
                # После операции сетка перестраивается и покажет фактическое состояние.
                actions.set_enabled(title.title_id, state, lambda _ok: switch.set_sensitive(True))
                return False

            sw.connect("state-set", on_state)
            bottom.append(sw)
        else:
            # Строка той же высоты, что с переключателем: при показе системных модулей
            # (у них переключатель) высота карточек не прыгает.
            bottom.append(_HeightStrut(Gtk.Switch(valign=Gtk.Align.CENTER)))
        info.append(bottom)
        card.append(info)
        self.set_child(card)
        self.set_tooltip_text(f"{title.name}\n{title.title_id}")


class ModsPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.titles: list[ModTitle] = []
        self.actions = ModActions(ctx, self, self.reload)
        self._loading = False

        self.nav = Adw.NavigationView(vexpand=True)
        self.nav.add(self._build_grid_page())
        self.append(self.nav)

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._loaded_once = False
        self._open_after_reload = ""  # открыть игру после перечитывания (читы из базы)
        self._on_state()
        self._install_drop(self.grid_page)

    # ================================================================ сетка игр
    def _build_grid_page(self) -> Adw.NavigationPage:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for side in ("top", "start", "end"):
            getattr(root, f"set_margin_{side}")(24)

        header = Gtk.Box(spacing=12)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        titles.append(label("Моды и читы", ("nx-page-title",)))
        self.subtitle = label("", ("nx-page-sub",), wrap=True)
        titles.append(self.subtitle)
        header.append(titles)

        group = Gio.SimpleActionGroup()
        zip_action = Gio.SimpleAction.new("install-zip", GLib.VariantType.new("s"))
        zip_action.connect("activate", lambda _a, tid: self._choose_zip(tid.get_string() or None))
        group.add_action(zip_action)
        self.insert_action_group("mods", group)
        install = self.install_button()
        install.set_valign(Gtk.Align.CENTER)
        header.append(install)
        cheats_btn = button("Читы из базы", "input-gaming-symbolic", ("nx-soft",),
                            tooltip="Скачать читы для любой игры",
                            on_click=lambda _b: self._cheats_for_game())
        cheats_btn.set_valign(Gtk.Align.CENTER)
        header.append(cheats_btn)
        header.append(button(icon="view-refresh-symbolic", css=("flat", "circular"),
                             tooltip="Обновить", on_click=lambda _b: self.reload()))
        root.append(header)

        self.search = Gtk.SearchEntry(placeholder_text="Поиск по названию или Title ID")
        self.search.add_css_class("nx-search")
        self.search.connect("search-changed", lambda *_a: self.flow.invalidate_filter())
        search_row = Gtk.Box(spacing=10)
        self.search.set_hexpand(True)
        search_row.append(self.search)
        # Системные модули (sys-clk, SaltyNX…) — не игры; по умолчанию скрыты.
        self.system_btn = Gtk.ToggleButton(active=self.ctx.settings.show_system_mods,
                                           valign=Gtk.Align.CENTER,
                                           tooltip_text="Показывать системные модули "
                                                        "(sys-clk, SaltyNX и т. п.)")
        self.system_btn.add_css_class("nx-soft")
        self.system_btn.set_visible(False)
        self.system_btn.connect("toggled", self._on_system_toggled)
        search_row.append(self.system_btn)
        root.append(search_row)

        self.flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                min_children_per_line=1, max_children_per_line=12,
                                column_spacing=16, row_spacing=18, valign=Gtk.Align.START)
        self.flow.add_css_class("nx-games")
        self.flow.set_filter_func(self._filter)
        self.flow.connect("child-activated", lambda _f, child: self.open_title(child.title))
        self.flow.set_margin_bottom(24)
        self.flow.set_margin_top(4)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(self.flow)
        self.stack.add_named(sw, "grid")

        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        loading.append(sp)
        loading.append(label("Сканируем atmosphere/contents…", ("nx-dim",), xalign=0.5))
        self.stack.add_named(loading, "loading")

        self.empty = Adw.StatusPage(
            icon_name="applications-games-symbolic", title="Модов пока нет",
            description="Перетащите сюда папку или ZIP-архив с модом, либо нажмите "
                        "«Установить мод». Поддерживаются структуры atmosphere/contents/…, "
                        "&lt;Title ID&gt;/romfs и просто romfs/exefs.")
        self.stack.add_named(self.empty, "empty")
        self.error = Adw.StatusPage(icon_name="dialog-error-symbolic", title="Ошибка")
        retry = button("Повторить", "view-refresh-symbolic", ("nx-soft", "pill"),
                       on_click=lambda _b: self.reload())
        retry.set_halign(Gtk.Align.CENTER)
        self.error.set_child(retry)
        self.stack.add_named(self.error, "error")
        self.stack.add_named(disconnected_status(self.ctx), "offline")
        self.no_results = Adw.StatusPage(icon_name="edit-find-symbolic", title="Ничего не найдено")
        self.stack.add_named(self.no_results, "noresults")
        root.append(self.stack)

        self.grid_page = Adw.NavigationPage(title="Моды", tag="grid")
        self.grid_page.set_child(root)
        return self.grid_page

    def install_button(self, target: str | None = None) -> Adw.SplitButton:
        """Кнопка установки: нажатие — папка, стрелка — ZIP-архив."""
        btn = Adw.SplitButton()
        btn.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="Установить мод"))
        btn.add_css_class("suggested-action")
        btn.set_tooltip_text("Выбрать папку с модом (или перетащите папку/ZIP в окно)")
        btn.connect("clicked", lambda _b: self._choose_folder(target))
        menu = Gio.Menu()
        item = Gio.MenuItem.new("Из ZIP-архива…", None)
        item.set_action_and_target_value("mods.install-zip", GLib.Variant("s", target or ""))
        menu.append_item(item)
        btn.set_menu_model(menu)
        return btn

    def _filter(self, child: GameCard) -> bool:
        q = self.search.get_text().strip().lower()
        if not q:
            return not child.title.is_system or self.system_btn.get_active()
        return q in child.title.name.lower() or q in child.title.title_id.lower()

    def _on_system_toggled(self, btn: Gtk.ToggleButton) -> None:
        self.ctx.settings.show_system_mods = btn.get_active()
        self.ctx.settings.save()
        self._sync_system_btn()
        self.flow.invalidate_filter()

    def _sync_system_btn(self) -> None:
        n = sum(1 for t in self.titles if t.is_system)
        self.system_btn.set_visible(n > 0)
        self.system_btn.set_label(("Скрыть системные" if self.system_btn.get_active()
                                   else "Системные модули") + f" · {n}")

    def _on_state(self) -> None:
        if self.ctx.session.sd_ready:
            if self.get_mapped() or not self._loaded_once:
                self.reload()
        else:
            # После переподключения (или смены режима DBI) список надо перечитать,
            # даже если раздел в этот момент не открыт.
            self._loaded_once = False
            self.stack.set_visible_child_name("offline")
            self.subtitle.set_text("")

    def on_shown(self) -> None:
        stale = self.stack.get_visible_child_name() == "offline"
        if self.ctx.session.sd_ready and (not self._loaded_once or stale):
            self.reload()

    def reload(self) -> None:
        if not self.ctx.session.sd_ready:
            self.stack.set_visible_child_name("offline")
            return
        if self._loading:
            return
        self._loading = True
        if not self.titles:
            self.stack.set_visible_child_name("loading")
        path = self.actions.contents_path
        disabled = self.actions.disabled_path

        def done(titles: list[ModTitle]) -> None:
            self._loading = False
            self._loaded_once = True
            self.titles = titles
            self.actions.existing_tids = {t.title_id for t in titles}
            self.actions.titles = {t.title_id: t for t in titles}
            self._fill()
            self._refresh_detail()
            tid, self._open_after_reload = self._open_after_reload, ""
            match = next((t for t in titles if t.title_id == tid), None)
            if match is not None:
                self.open_title(match)
                self._show_cheats_tab()

        def fail(exc: BaseException) -> None:
            self._loading = False
            self.error.set_description(friendly_error(exc))
            self.stack.set_visible_child_name("error")

        self.ctx.session.run(lambda c: list_mod_titles(c, path, self.ctx.name_of, disabled),
                             done, fail)

    def _fill(self) -> None:
        self.flow.remove_all()
        for t in self.titles:
            self.flow.append(GameCard(self.ctx, t, self.actions))
        games = [t for t in self.titles if not t.is_system]
        unknown = sum(1 for t in games if not t.is_known)
        off = sum(1 for t in games if not t.enabled)
        self.subtitle.set_text(f"Игры с модами и читами: {len(games)}"
                               + (f" · не распознано {unknown}" if unknown else "")
                               + (f" · отключено {off}" if off else ""))
        self._sync_system_btn()
        self.stack.set_visible_child_name("grid" if self.titles else "empty")

    # ================================================================ установка
    def _choose_folder(self, target: str | None = None) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        choose_folder(self.get_root(), "Папка с модом", lambda p: self.actions.install(p, target))

    def _choose_zip(self, target: str | None = None) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        choose_files(self.get_root(), "ZIP-архив с модом",
                     lambda paths: self.actions.install(paths[0], target),
                     [("ZIP-архивы", ["*.zip", "*.ZIP"])], multiple=False)

    def _install_drop(self, widget: Gtk.Widget, target: str | None = None) -> None:
        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)

        def on_drop(_t, value, _x, _y) -> bool:
            files = [f.get_path() for f in value.get_files() if f.get_path()]
            if not files:
                return False
            self.actions.install(files[0], target)
            return True

        drop.connect("drop", on_drop)
        widget.add_controller(drop)

    # ================================================================ читы из базы
    def _cheats_for_game(self) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        from .cheats_catalog import CheatsCatalog
        from .game_picker import GamePicker

        def picked(tid: str) -> None:
            def installed() -> None:
                self._open_after_reload = tid
                self.reload()

            CheatsCatalog(self.ctx, tid, rjoin(self.actions.title_path(tid), "cheats"),
                          installed).present(self)

        known = [t for t in self.titles if t.is_known and not t.is_system]
        GamePicker(self.ctx, picked, "Читы для игры",
                   preset=[self.ctx.titledb.get(t.title_id) for t in known
                           if self.ctx.titledb.get(t.title_id)]).present(self)

    # ================================================================ страница игры
    def open_title(self, title: ModTitle) -> None:
        page = GameDetailPage(self.ctx, self, title)
        self.nav.push(page)

    def _show_cheats_tab(self) -> None:
        page = self.nav.get_visible_page()
        if isinstance(page, GameDetailPage):
            page.views.set_visible_child_name("cheats")

    def _refresh_detail(self) -> None:
        page = self.nav.get_visible_page()
        if isinstance(page, GameDetailPage):
            match = next((t for t in self.titles if t.title_id == page.title.title_id), None)
            if match is None:
                self.nav.pop_to_tag("grid")
            else:
                page.update_title(match)


class GameDetailPage(Adw.NavigationPage):
    def __init__(self, ctx: AppContext, mods: ModsPage, title: ModTitle):
        super().__init__(title=title.name, tag=f"title-{title.title_id}")
        self.ctx = ctx
        self.mods = mods
        self.title = title
        self.actions = mods.actions

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for side in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{side}")(24)

        back = button("Все игры", "go-previous-symbolic", ("flat",),
                      on_click=lambda _b: mods.nav.pop())
        back.set_halign(Gtk.Align.START)
        root.append(back)

        # ---- шапка
        head = Gtk.Box(spacing=22)
        head.add_css_class("nx-detail-header")
        head.append(GameCover(ctx, title.title_id if title.is_known else "", title.name, 132, 132,
                              "nx-cover-round"))
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True,
                       valign=Gtk.Align.CENTER)
        info.append(label(title.name, ("nx-detail-title",), wrap=True))
        meta = Gtk.Box(spacing=8)
        tid_chip = label(title.title_id, ("nx-chip", "nx-mono"), selectable=True)
        meta.append(tid_chip)
        self.tags_box = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER)
        meta.append(self.tags_box)
        info.append(meta)

        actions = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=6,
                              column_spacing=8, row_spacing=8, homogeneous=False)
        actions.set_margin_top(8)
        actions.append(mods.install_button(title.title_id))
        actions.append(button("Резервная копия", "document-save-symbolic", ("nx-soft",),
                              on_click=lambda _b: self.actions.backup(self.title.title_id)))
        actions.append(button("Удалить моды", "user-trash-symbolic", ("destructive-action",),
                              on_click=lambda _b: self.actions.delete(
                                  title.title_id, on_deleted=lambda: mods.nav.pop())))
        info.append(actions)
        head.append(info)

        # Включение мода без удаления файлов (читы при этом остаются).
        self.toggle_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                                  valign=Gtk.Align.CENTER)
        self.toggle_box.add_css_class("nx-toggle-card")
        self.toggle_label = label("", ("heading",), xalign=0.5)
        self.toggle = Gtk.Switch(halign=Gtk.Align.CENTER)
        self._toggle_handler = self.toggle.connect("state-set", self._on_toggle)
        self.toggle_box.append(self.toggle)
        self.toggle_box.append(self.toggle_label)
        head.append(self.toggle_box)
        root.append(head)

        # ---- вкладки: файлы, читы, копии
        self.views = Adw.ViewStack(vexpand=True)
        self.pane = RemotePane(ctx, "Файлы мода", "На консоли",
                               root_getter=lambda: self.title.files_path)
        self.pane.set_size_request(-1, 380)
        self.pane.on_transfer = self._download_items
        self.pane.on_drop_paths = lambda paths, dest: (
            ctx.transfers.upload(paths, dest, on_finished=lambda _j: self.pane.refresh()),
            ctx.toast("Загрузка добавлена в очередь"))
        self.files_view = self.views.add_titled_with_icon(self.pane, "files", "Файлы",
                                                          "folder-symbolic")

        self.cheats = CheatsView(ctx, title.title_id,
                                 lambda: rjoin(self.actions.title_path(self.title.title_id),
                                               "cheats"),
                                 mods.reload)
        self.cheats_view = self.views.add_titled_with_icon(self.cheats, "cheats", "Читы",
                                                           "input-gaming-symbolic")

        backups_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        bh = Gtk.Box()
        bh.append(label("Резервные копии мода на ПК — восстанавливаются на консоль одной кнопкой",
                        ("nx-dim",), wrap=True))
        bh.get_first_child().set_hexpand(True)
        bh.append(button(icon="folder-open-symbolic", css=("flat", "circular"),
                         tooltip="Открыть папку копий",
                         on_click=lambda _b: self._open_backup_dir()))
        backups_box.append(bh)
        self.backup_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.backup_list.add_css_class("boxed-list")
        self.backup_list.set_valign(Gtk.Align.START)
        backups_box.append(self.backup_list)
        self.backups_view = self.views.add_titled_with_icon(backups_box, "backups", "Копии на ПК",
                                                            "document-save-symbolic")
        self.views.connect("notify::visible-child-name", lambda *_a: self._on_tab())

        switcher = Adw.InlineViewSwitcher(stack=self.views, halign=Gtk.Align.START)
        switcher.add_css_class("nx-tabs")
        root.append(switcher)
        root.append(self.views)

        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(root)
        self.set_child(scroller)
        mods._install_drop(head, title.title_id)
        self.update_title(title)

    def _on_tab(self) -> None:
        if self.views.get_visible_child_name() == "cheats":
            self.cheats.reload()

    def _on_toggle(self, switch: Gtk.Switch, state: bool) -> bool:
        switch.set_sensitive(False)
        self.actions.set_enabled(self.title.title_id, state,
                                 lambda _ok: switch.set_sensitive(True))
        return False

    def update_title(self, title: ModTitle) -> None:
        self.title = title
        while (c := self.tags_box.get_first_child()) is not None:
            self.tags_box.remove(c)
        if not title.enabled:
            self.tags_box.append(tag("Отключён"))
        for t in title.tags:
            self.tags_box.append(tag(t, TAG_COLORS.get(t, "")))
        self.toggle_box.set_visible(title.has_toggle)
        with self.toggle.handler_block(self._toggle_handler):
            self.toggle.set_active(title.enabled)
            self.toggle.set_state(title.enabled)
        self.toggle_label.set_text("Мод включён" if title.enabled else "Мод отключён")
        self.pane.subtitle_label.set_text("На консоли" if title.enabled
                                          else "Отключён · atmosphere/contents_disabled")
        if rnorm(title.files_path) != self.pane.home:
            self.pane.reset_home()  # мод перенесён (включён или отключён)
        else:
            self.pane.refresh()
        if self.views.get_visible_child_name() == "cheats":
            self.cheats.reload()
        self._fill_backups()

    def _fill_backups(self) -> None:
        self.backup_list.remove_all()
        backups = self.actions.backups(self.title.title_id)
        self.backups_view.set_badge_number(len(backups))
        if not backups:
            row = Adw.ActionRow(title="Копий пока нет",
                                subtitle="Нажмите «Резервная копия», чтобы сохранить текущий мод на ПК")
            row.add_prefix(Gtk.Image.new_from_icon_name("document-save-symbolic"))
            self.backup_list.append(row)
            return
        for b in backups:
            try:
                when = datetime.strptime(b.name, "%Y-%m-%d_%H-%M-%S").strftime("%d.%m.%Y, %H:%M")
            except ValueError:
                when = b.name
            row = Adw.ActionRow(title=when, subtitle=human_size(dir_size(b)))
            row.add_prefix(Gtk.Image.new_from_icon_name("folder-documents-symbolic"))
            restore = button(icon="document-send-symbolic", css=("flat",),
                             tooltip="Восстановить на консоль",
                             on_click=lambda _b, p=b: self.actions.restore(self.title.title_id, p))
            open_btn = button(icon="folder-open-symbolic", css=("flat",), tooltip="Открыть",
                              on_click=lambda _b, p=b: open_local_folder(str(p)))
            delete = button(icon="user-trash-symbolic", css=("flat",), tooltip="Удалить копию",
                            on_click=lambda _b, p=b: self.actions.delete_backup(p))
            for w in (restore, open_btn, delete):
                w.set_valign(Gtk.Align.CENTER)
                row.add_suffix(w)
            self.backup_list.append(row)

    def _open_backup_dir(self) -> None:
        p = self.actions.backup_root(self.title.title_id)
        p.mkdir(parents=True, exist_ok=True)
        open_local_folder(str(p))

    def _download_items(self, items) -> None:
        from ..core.transfers import Source
        dest = str(self.ctx.settings.backup_path / "Downloads")
        Path(dest).mkdir(parents=True, exist_ok=True)
        self.ctx.transfers.download([Source(i.path, i.is_dir, i.size) for i in items], dest)
        self.ctx.toast(f"Скачивание в {dest}")
