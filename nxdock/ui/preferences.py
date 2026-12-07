"""Окно настроек."""

from __future__ import annotations

import threading
from pathlib import Path

from gi.repository import Adw, Gtk

from ..core.console import JOYCON_COLORS, LITE_COLORS, MODELS
from ..core.paths import plural
from ..core.settings import TITLEDB_URL_DEFAULT
from ..core.tasks import idle, run_async
from .console_art import ConsoleArt
from .context import AppContext
from .widgets import button, choose_files, choose_folder


class PreferencesDialog(Adw.PreferencesDialog):
    def __init__(self, ctx: AppContext):
        super().__init__(title="Настройки", search_enabled=False)
        self.ctx = ctx
        s = ctx.settings
        self._cancel: threading.Event | None = None

        # ---------------------------------------------------- подключение
        page = Adw.PreferencesPage(title="Подключение", icon_name="insert-link-symbolic")
        g = Adw.PreferencesGroup(title="FTP", description="Параметры, которые обычно не нужно менять")
        self.passive = Adw.SwitchRow(title="Пассивный режим (PASV)",
                                     subtitle="Рекомендуется для DBI и большинства домашних сетей",
                                     active=s.passive_mode)
        self.sdroot = Adw.EntryRow(title="Корень SD-карты на сервере (пусто — автоопределение)",
                                   text=s.sd_root)
        for r in (self.passive, self.sdroot):
            g.add(r)
        page.add(g)

        g2 = Adw.PreferencesGroup(title="Папки")
        self.backup_row = Adw.ActionRow(title="Резервные копии", subtitle=s.backup_dir)
        self.backup_row.add_suffix(button(icon="document-open-symbolic", css=("flat",),
                                          tooltip="Выбрать папку",
                                          on_click=lambda _b: self._choose_backup()))
        g2.add(self.backup_row)
        page.add(g2)
        self.add(page)

        # ---------------------------------------------------- база игр
        page2 = Adw.PreferencesPage(title="База игр", icon_name="applications-games-symbolic")
        g3 = Adw.PreferencesGroup(
            title="Title ID → название",
            description="Локальная база для отображения названий игр вместо кодов в "
                        "atmosphere/contents и сохранениях.")
        self.db_row = Adw.ActionRow(title="Текущая база")
        self._update_db_row()
        g3.add(self.db_row)
        self.url_row = Adw.EntryRow(title="Источник обновления (JSON blawar/titledb)",
                                    text=s.titledb_url)
        g3.add(self.url_row)

        self.update_row = Adw.ActionRow(title="Обновить из интернета",
                                        subtitle="Скачается около 90 МБ, займёт около минуты")
        self.progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, visible=False)
        self.progress.set_size_request(120, -1)
        self.update_btn = button("Обновить", css=("suggested-action",),
                                 on_click=lambda _b: self._update_db())
        self.update_btn.set_valign(Gtk.Align.CENTER)
        self.update_row.add_suffix(self.progress)
        self.update_row.add_suffix(self.update_btn)
        g3.add(self.update_row)

        imp = Adw.ActionRow(title="Импорт из файла",
                            subtitle="JSON blawar/titledb или словарь {\"TitleID\": \"Название\"}")
        imp_btn = button("Выбрать…", css=("flat",), on_click=lambda _b: self._import())
        imp_btn.set_valign(Gtk.Align.CENTER)
        imp.add_suffix(imp_btn)
        g3.add(imp)
        page2.add(g3)

        g4 = Adw.PreferencesGroup(title="Обложки")
        self.covers = Adw.SwitchRow(title="Загружать обложки игр",
                                    subtitle="Иконки eShop кэшируются в ~/.cache/nxdock",
                                    active=s.download_covers)
        g4.add(self.covers)
        page2.add(g4)
        self.add(page2)

        self.add(self._console_page())
        self.connect("closed", lambda *_a: self._save())

    # ---------------------------------------------------- консоль
    def _console_page(self) -> Adw.PreferencesPage:
        s = self.ctx.settings
        page = Adw.PreferencesPage(title="Консоль", name="console",
                                   icon_name="video-display-symbolic")
        self.art = ConsoleArt(300, 130)
        self.art.set_halign(Gtk.Align.CENTER)
        self.art.set_margin_bottom(6)
        preview = Adw.PreferencesGroup()
        preview.add(self.art)
        page.add(preview)

        g = Adw.PreferencesGroup()
        self._models = list(MODELS)
        self.model_row = Adw.ComboRow(title="Модель",
                                      model=Gtk.StringList.new(list(MODELS.values())))
        self.model_row.set_selected(self._models.index(s.console_model)
                                    if s.console_model in self._models else 0)
        g.add(self.model_row)

        def combo(title: str, colors: dict, current: str) -> Adw.ComboRow:
            keys = list(colors)
            row = Adw.ComboRow(title=title,
                               model=Gtk.StringList.new([n for n, _c in colors.values()]))
            row.set_selected(keys.index(current) if current in keys else 0)
            row.keys = keys
            return row

        self.left_row = combo("Левый Joy-Con", JOYCON_COLORS, s.joycon_left)
        self.right_row = combo("Правый Joy-Con", JOYCON_COLORS, s.joycon_right)
        self.lite_row = combo("Цвет корпуса", LITE_COLORS, s.lite_color)
        for row in (self.left_row, self.right_row, self.lite_row):
            g.add(row)
        for row in (self.model_row, self.left_row, self.right_row, self.lite_row):
            row.connect("notify::selected", lambda *_a: self._console_changed())
        page.add(g)
        self._console_changed(save=False)
        return page

    def _console_changed(self, save: bool = True) -> None:
        s = self.ctx.settings
        s.console_model = self._models[self.model_row.get_selected()]
        s.joycon_left = self.left_row.keys[self.left_row.get_selected()]
        s.joycon_right = self.right_row.keys[self.right_row.get_selected()]
        s.lite_color = self.lite_row.keys[self.lite_row.get_selected()]
        lite = s.console_model == "lite"
        self.left_row.set_visible(bool(s.console_model) and not lite)
        self.right_row.set_visible(bool(s.console_model) and not lite)
        self.lite_row.set_visible(lite)
        self.art.set_visible(bool(s.console_model))
        self.art.set_console(s.console_model, s.joycon_left, s.joycon_right, s.lite_color)
        if save:
            s.save()
            if self.ctx.window is not None:
                self.ctx.window.sync_console()

    def _update_db_row(self) -> None:
        self.db_row.set_subtitle(f"{len(self.ctx.titledb)} игр · {self.ctx.titledb.source}")

    def _choose_backup(self) -> None:
        def done(path: str) -> None:
            self.ctx.settings.backup_dir = path
            self.backup_row.set_subtitle(path)
            self.ctx.settings.save()

        choose_folder(self.get_root(), "Папка для резервных копий", done,
                      self.ctx.settings.backup_dir)

    def _save(self) -> None:
        if self._cancel:
            self._cancel.set()
        s = self.ctx.settings
        changed_root = s.sd_root != self.sdroot.get_text().strip()
        s.passive_mode = self.passive.get_active()
        s.sd_root = self.sdroot.get_text().strip()
        s.titledb_url = self.url_row.get_text().strip() or TITLEDB_URL_DEFAULT
        s.download_covers = self.covers.get_active()
        s.save()
        if changed_root and self.ctx.session.is_connected:
            self.ctx.toast("Корень SD-карты изменён — переподключитесь, чтобы применить")

    def _update_db(self) -> None:
        url = self.url_row.get_text().strip() or TITLEDB_URL_DEFAULT
        self._cancel = threading.Event()
        cancel = self._cancel
        self.update_btn.set_sensitive(False)
        self.progress.set_visible(True)
        self.progress.set_fraction(0)

        def progress(frac: float, text: str) -> None:
            idle(self._set_progress, frac, text)

        def done(count: int) -> None:
            self.update_btn.set_sensitive(True)
            self.progress.set_visible(False)
            self.update_row.set_subtitle(f"Обновлено: {plural(count, 'игра', 'игры', 'игр')}")
            self._update_db_row()
            self.ctx.toast(f"База игр обновлена: {plural(count, 'игра', 'игры', 'игр')}")
            self._notify_db()

        def fail(exc: BaseException) -> None:
            self.update_btn.set_sensitive(True)
            self.progress.set_visible(False)
            self.update_row.set_subtitle(f"Ошибка: {exc}")

        run_async(lambda: self.ctx.titledb.update_from_url(url, progress, cancel), done, fail)

    def _set_progress(self, frac: float, text: str) -> None:
        self.progress.set_fraction(frac)
        self.update_row.set_subtitle(text)

    def _import(self) -> None:
        def chosen(paths: list[str]) -> None:
            run_async(lambda: self.ctx.titledb.import_file(Path(paths[0])),
                      lambda n: (self._update_db_row(), self.ctx.toast(f"Импортировано: {plural(n, 'игра', 'игры', 'игр')}"),
                                 self._notify_db()),
                      lambda exc: self.ctx.toast(f"Ошибка импорта: {exc}"))

        choose_files(self.get_root(), "База игр", chosen,
                     [("JSON", ["*.json", "*.json.gz"])], multiple=False)


    def _notify_db(self) -> None:
        if self.ctx.window is not None:
            self.ctx.window.on_titledb_changed()
