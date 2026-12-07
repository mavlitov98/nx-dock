"""Homebrew: список приложений и оверлеев, обновление из GitHub с резервной копией."""

from __future__ import annotations

import threading
from pathlib import Path

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from ..core import github, homebrew
from ..core.ftp_client import FtpClient, friendly_error
from ..core.github import Release
from ..core.homebrew import HomebrewApp
from ..core.mods import backup_stamp
from ..core.paths import CACHE_DIR, human_size
from ..core.tasks import run_async
from ..core.transfers import Direction, FileOp, JobStatus, Source, TransferJob
from .context import AppContext
from .store_view import StoreView
from .widgets import (alert, button, card, confirm, disconnected_status, icon_bubble,
                      label, page_head)

ICON_SIZE = 48


PLACEHOLDER_AUTHORS = {"unspecified author", "unknown", "author", "n/a"}


class AppRow(Adw.ActionRow):
    def __init__(self, page: "HomebrewPage", app: HomebrewApp, key: str):
        super().__init__()
        self.key = key  # для действий меню (в пути бывают пробелы и двоеточия)
        self.page = page
        self.app = app
        self.release: Release | None = None
        self.set_title_lines(1)
        self.set_subtitle_lines(1)

        self.icon_slot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.icon_slot.set_size_request(ICON_SIZE, ICON_SIZE)
        self.add_prefix(self.icon_slot)

        self.status = label("", ("nx-chip",))
        self.status.set_valign(Gtk.Align.CENTER)
        self.status.set_visible(False)
        self.add_suffix(self.status)
        self.update_btn = button("Обновить", "software-update-available-symbolic",
                                 ("suggested-action", "nx-compact"),
                                 on_click=lambda _b: page.update_app(self))
        self.update_btn.set_valign(Gtk.Align.CENTER)
        self.update_btn.set_visible(False)
        self.add_suffix(self.update_btn)

        self.menu_btn = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER,
                                       tooltip_text="Действия")
        self.menu_btn.add_css_class("flat")
        self.add_suffix(self.menu_btn)
        self.refresh()

    def refresh(self) -> None:
        a = self.app
        self.set_title(GLib.markup_escape_text(a.display_name))
        parts = []
        author = (a.info.author or "").strip()
        if author and author.strip("-–— ") and author.lower() not in PLACEHOLDER_AUTHORS:
            parts.append(author)
        if a.info.version:
            ver = f"v{a.info.version.lstrip('vV')}"
            if self.update_btn.get_visible() and self.release is not None:
                ver += f" → {github.display_version(homebrew.release_version(self.release))}"
            parts.append(ver)
        parts.append(human_size(a.size))
        parts.append(a.path.split("/switch/", 1)[-1] if "/switch/" in a.path else a.filename)
        self.set_subtitle(GLib.markup_escape_text(" · ".join(parts)))
        self.set_tooltip_text(a.path)

        while (c := self.icon_slot.get_first_child()) is not None:
            self.icon_slot.remove(c)
        if a.info.icon and Path(a.info.icon).exists():
            try:
                tex = Gdk.Texture.new_from_filename(a.info.icon)
                # Image, а не Picture: Picture растягивается до размера картинки
                # (иконки оверлеев бывают крупнее) и раздувает строку.
                pic = Gtk.Image.new_from_paintable(tex)
                pic.set_pixel_size(ICON_SIZE)
                pic.set_overflow(Gtk.Overflow.HIDDEN)
                pic.add_css_class("nx-app-icon")
                self.icon_slot.append(pic)
            except GLib.Error:
                pass
        if self.icon_slot.get_first_child() is None:
            bubble = icon_bubble("application-x-executable-symbolic"
                                 if a.kind == "app" else "view-grid-symbolic",
                                 "" if a.kind == "app" else "yellow", 22)
            bubble.set_size_request(ICON_SIZE, ICON_SIZE)  # вровень с иконками приложений
            self.icon_slot.append(bubble)

        menu = Gio.Menu()
        key = self.key
        menu.append("Скачать на ПК", f"hb.download::{key}")
        menu.append("Показать в Файлах", f"hb.reveal::{key}")
        if homebrew.list_app_backups(self.page.ctx.settings.backup_path, a):
            menu.append("Вернуть предыдущую версию", f"hb.rollback::{key}")
        if self.release is not None:
            menu.append("Страница проекта", f"hb.project::{key}")
        menu.append("Удалить с консоли", f"hb.delete::{key}")
        self.menu_btn.set_menu_model(menu)

    def set_release(self, rel: Release | None, error: str = "") -> None:
        self.release = rel
        for c in ("success", "accent", "warning"):
            self.status.remove_css_class(c)
        if rel is None:
            self.status.set_visible(bool(error))
            self.status.set_text("Нет данных")
            self.status.set_tooltip_text(error)
            self.update_btn.set_visible(False)
        elif homebrew.is_update(self.app, rel) and homebrew.find_asset(self.app.catalog, rel):
            self.update_btn.set_tooltip_text(
                f"Обновить до {github.display_version(homebrew.release_version(rel))}")
            self.update_btn.set_visible(True)
            self.status.set_visible(False)
        else:
            self.status.set_text("Актуальная версия")
            self.status.add_css_class("success")
            self.status.set_visible(True)
            self.update_btn.set_visible(False)
        self.refresh()


class HomebrewPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self.rows: dict[str, AppRow] = {}
        self.by_key: dict[str, AppRow] = {}
        self._loading = False
        self._loaded_for: str | None = None
        self._meta_cancel: threading.Event | None = None
        # Шапка и список в одной колонке: на широком окне они стоят на одной линии.
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        for side in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{side}")(24)

        header, self.subtitle, actions = page_head(
            "Homebrew", "Приложения из папки switch и оверлеи Ultrahand")
        # Одна кнопка: перечитать список и заново проверить обновления на GitHub.
        # Без неё обновления проверяются сами при открытии (ответы кэшируются).
        self.refresh_btn = button(icon="view-refresh-symbolic", css=("flat", "circular"),
                                  tooltip="Обновить список и проверить обновления",
                                  on_click=lambda _b: self._refresh_current())
        actions.append(self.refresh_btn)
        self._force_check = False
        root.append(header)

        group = Gio.SimpleActionGroup()
        for name, cb in (("download", self._download), ("reveal", self._reveal),
                         ("rollback", self._rollback), ("delete", self._delete),
                         ("project", self._project)):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            a.connect("activate", lambda _a, v, cb=cb: (r := self.by_key.get(v.get_string()))
                      and cb(r))
            group.add_action(a)
        self.insert_action_group("hb", group)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True,
                               vhomogeneous=False)
        self.stack.add_named(disconnected_status(ctx), "offline")
        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        loading.append(sp)
        loading.append(label("Ищем приложения в папке switch…", ("nx-dim",), xalign=0.5))
        self.stack.add_named(loading, "loading")
        empty = Adw.StatusPage(icon_name="application-x-executable-symbolic",
                               title="Homebrew не найден",
                               description="В папке switch на SD-карте нет файлов .nro.")
        empty.add_css_class("nx-empty")
        self.stack.add_named(empty, "empty")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.apps_card, apps_head = card("Приложения", "Запускаются из Homebrew Menu",
                                  "application-x-executable-symbolic")
        self.apps_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.apps_list.add_css_class("boxed-list")
        self.apps_count = self._collapsible(self.apps_card, apps_head, self.apps_list, "app")
        content.append(self.apps_card)
        self.ovl_card, ovl_head = card("Оверлеи", "Открываются поверх игр (L + ↓ + R3)",
                                 "view-grid-symbolic", "yellow")
        self.ovl_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.ovl_list.add_css_class("boxed-list")
        self.ovl_count = self._collapsible(self.ovl_card, ovl_head, self.ovl_list, "overlay")
        content.append(self.ovl_card)
        content.append(label("Обновления берутся из официальных релизов на GitHub. Перед заменой "
                             "текущая версия сохраняется на ПК — её можно вернуть из меню «⋯».",
                             ("nx-dim", "caption"), wrap=True))
        self.stack.add_named(content, "list")

        # Вкладки: установленное на консоли и магазин (каталог доступен и без подключения).
        self.store = StoreView(ctx, self._installed_binaries, self.reload)
        self.views = Adw.ViewStack(vhomogeneous=False)
        self.views.add_titled_with_icon(self.stack, "installed", "На консоли",
                                        "drive-removable-media-symbolic")
        self.views.add_titled_with_icon(self.store, "store", "Магазин",
                                        "system-software-install-symbolic")
        self.views.connect("notify::visible-child-name", lambda *_a: self._on_tab())
        switcher = Adw.InlineViewSwitcher(stack=self.views, halign=Gtk.Align.START)
        switcher.add_css_class("round")
        root.append(switcher)
        root.append(self.views)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(root)
        self.append(sw)

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._on_state()

    def _collapsible(self, card_box: Gtk.Box, head: Gtk.Box, body: Gtk.Widget,
                     key: str) -> Gtk.Label:
        """Раздел сворачивается щелчком по шапке или стрелкой; состояние запоминается.

        Возвращает метку с числом элементов: она видна и у свёрнутого раздела.
        """
        collapsed = key in self.ctx.settings.homebrew_collapsed
        # Отступ — у содержимого, а не у карточки: у свёрнутой не остаётся пустой полосы.
        card_box.set_spacing(0)
        body.set_margin_top(14)
        revealer = Gtk.Revealer(child=body, reveal_child=not collapsed,
                                transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN,
                                transition_duration=220)
        card_box.append(revealer)

        count = label("", ("nx-chip",))
        count.set_valign(Gtk.Align.CENTER)
        head.append(count)
        arrow = Gtk.Button(icon_name="pan-down-symbolic", valign=Gtk.Align.CENTER)
        arrow.add_css_class("flat")
        arrow.add_css_class("circular")
        arrow.add_css_class("nx-collapse-arrow")
        head.append(arrow)

        def sync() -> None:
            shown = revealer.get_reveal_child()
            arrow.set_tooltip_text("Свернуть" if shown else "Развернуть")
            if shown:
                arrow.remove_css_class("collapsed")
            else:
                arrow.add_css_class("collapsed")

        def toggle(*_a) -> None:
            revealer.set_reveal_child(not revealer.get_reveal_child())
            hidden = set(self.ctx.settings.homebrew_collapsed)
            if revealer.get_reveal_child():
                hidden.discard(key)
            else:
                hidden.add(key)
            self.ctx.settings.homebrew_collapsed = sorted(hidden)
            self.ctx.settings.save()
            sync()

        arrow.connect("clicked", toggle)
        def on_head_click(_g, _n, x, y) -> None:
            picked = head.pick(x, y, Gtk.PickFlags.DEFAULT)
            if picked is not None and (picked is arrow or picked.is_ancestor(arrow)):
                return  # по стрелке — её собственный обработчик
            toggle()

        click = Gtk.GestureClick()
        click.connect("released", on_head_click)
        head.add_controller(click)
        head.set_cursor_from_name("pointer")
        sync()
        return count

    # ------------------------------------------------------------ вкладки
    def _on_tab(self) -> None:
        store_tab = self.views.get_visible_child_name() == "store"
        self.refresh_btn.set_tooltip_text("Обновить каталог магазина" if store_tab
                                          else "Обновить список и проверить обновления")
        # Счётчик приложений на консоли к магазину не относится. Прячем прозрачностью,
        # а не скрытием: место остаётся, и вкладки не прыгают при переключении.
        self.subtitle.set_opacity(0 if store_tab else 1)
        if store_tab:
            self.store.on_shown()

    def _refresh_current(self) -> None:
        if self.views.get_visible_child_name() == "store":
            self.store.load(force=True)
            self.store.refresh_installed()
        else:
            self._refresh_all()

    def _installed_binaries(self) -> dict[str, str]:
        """Установленные .nro: путь от корня SD (в нижнем регистре) → версия из файла."""
        root = self.ctx.session.sd_root.rstrip("/")
        out = {}
        for path, row in self.rows.items():
            rel = path[len(root):] if root and path.startswith(root + "/") else path
            out[rel.lstrip("/").lower()] = row.app.info.version or ""
        return out

    # ------------------------------------------------------------ список
    def on_shown(self) -> None:
        self._on_state()
        if self.views.get_visible_child_name() == "store":
            self.store.on_shown()

    def _on_state(self) -> None:
        if not self.ctx.session.sd_ready:
            if self._meta_cancel:
                self._meta_cancel.set()
            self.stack.set_visible_child_name("offline")
            self._loaded_for = None
            return
        key = f"{self.ctx.settings.host}|{self.ctx.session.sd_root}"
        if self._loaded_for != key and self.get_mapped():
            self.reload()

    def reload(self) -> None:
        if not self.ctx.session.sd_ready or self._loading:
            return
        self._loading = True
        self._loaded_for = f"{self.ctx.settings.host}|{self.ctx.session.sd_root}"
        if not self.rows:
            self.stack.set_visible_child_name("loading")
        root = self.ctx.session.sd_root

        def done(apps: list[HomebrewApp]) -> None:
            self._loading = False
            self._fill(apps)

        def fail(exc: BaseException) -> None:
            self._loading = False
            self.ctx.toast(f"Не удалось прочитать папку switch: {friendly_error(exc)}", 5)

        self.ctx.session.run(lambda c: homebrew.list_homebrew(c, root), done, fail)

    def _fill(self, apps: list[HomebrewApp]) -> None:
        self.apps_list.remove_all()
        self.ovl_list.remove_all()
        self.rows.clear()
        self.by_key.clear()
        for i, a in enumerate(apps):
            row = AppRow(self, a, f"r{i}")
            self.rows[a.path] = row
            self.by_key[row.key] = row
            (self.apps_list if a.kind == "app" else self.ovl_list).append(row)
        n_apps = sum(1 for a in apps if a.kind == "app")
        self.apps_card.set_visible(n_apps > 0)
        self.ovl_card.set_visible(len(apps) > n_apps)
        self.subtitle.set_text(f"Приложений: {n_apps} · оверлеев: {len(apps) - n_apps}")
        self.apps_count.set_text(str(n_apps))
        self.ovl_count.set_text(str(len(apps) - n_apps))
        self.stack.set_visible_child_name("list" if apps else "empty")
        self.store.refresh_installed()  # новые файлы на консоли — новые отметки в магазине
        self._load_meta([a for a in apps if not a.info.name and not a.info.version])

    def _load_meta(self, apps: list[HomebrewApp]) -> None:
        """Прочитать названия, версии и иконки из файлов (отдельное соединение, по одному)."""
        if self._meta_cancel:
            self._meta_cancel.set()
        cancel = self._meta_cancel = threading.Event()
        if not apps:
            self.check_updates()
            return
        client = self.ctx.session.new_client()

        def work() -> None:
            try:
                for a in apps:
                    if cancel.is_set():
                        return
                    try:
                        a.info = homebrew.load_info(client, a)
                    except Exception:  # noqa: BLE001 — оставляем имя файла
                        continue
                    a.catalog = homebrew.match_catalog(a)
                    GLib.idle_add(self._meta_ready, a)
            finally:
                client.close()

        run_async(work, lambda _r: not cancel.is_set() and self.check_updates())

    def _meta_ready(self, app: HomebrewApp) -> bool:
        row = self.rows.get(app.path)
        if row is not None and row.app is app:
            row.refresh()
            self.store.app_meta_changed()
        return False

    # ------------------------------------------------------------ обновления
    def _refresh_all(self) -> None:
        self._force_check = True
        self.reload()

    def check_updates(self, force: bool = False) -> None:
        force = force or self._force_check
        self._force_check = False
        rows = [r for r in self.rows.values() if r.app.catalog is not None]
        if not rows:
            if force:
                self.ctx.toast("Среди установленных нет приложений из каталога обновлений")
            return
        repos = sorted({r.app.catalog.repo for r in rows})
        self.refresh_btn.set_sensitive(False)

        def work() -> dict[str, tuple[Release | None, str]]:
            out = {}
            for repo in repos:
                try:
                    out[repo] = (github.latest_release(repo, 0 if force else 6 * 3600), "")
                except Exception as exc:  # noqa: BLE001
                    out[repo] = (None, friendly_error(exc))
            return out

        def done(res: dict[str, tuple[Release | None, str]]) -> None:
            self.refresh_btn.set_sensitive(True)
            updates = 0
            for r in self.rows.values():
                if r.app.catalog is not None and r.app.catalog.repo in res:
                    rel, err = res[r.app.catalog.repo]
                    r.set_release(rel, err)
                    updates += r.update_btn.get_visible()
            if force:
                errors = [e for _r, e in res.values() if e]
                if errors:
                    self.ctx.toast(errors[0], 5)
                else:
                    self.ctx.toast(f"Доступно обновлений: {updates}" if updates
                                   else "Все приложения из каталога актуальны")

        run_async(work, done, lambda exc: self.refresh_btn.set_sensitive(True))

    def update_app(self, row: AppRow) -> None:
        app, rel, entry = row.app, row.release, row.app.catalog
        if rel is None or entry is None or not self.ctx.session.sd_ready:
            return
        asset = homebrew.find_asset(entry, rel)
        if asset is None:
            return
        old = app.info.version or "неизвестна"
        new = homebrew.release_version(rel)

        def start() -> None:
            row.update_btn.set_sensitive(False)
            self.ctx.toast(f"Скачиваем {entry.title} {new}…", 2)
            dest = CACHE_DIR / "homebrew" / "downloads" / entry.repo.replace("/", "_") / \
                (rel.tag or "latest") / asset.name

            def fetch() -> Path:
                return homebrew.extract_update(entry, github.download(asset, dest))

            run_async(fetch, lambda path: self._upload_update(row, path, new),
                      lambda exc: (row.update_btn.set_sensitive(True),
                                   alert(self, "Обновление не скачано", friendly_error(exc))))

        confirm(self, f"Обновить {entry.title}?",
                f"Установлена версия {old}, будет установлена {new} из релиза на GitHub. "
                "Текущий файл сохранится на ПК, его можно будет вернуть.",
                "Обновить", start, destructive=False)

    def _upload_update(self, row: AppRow, new_file: Path, version: str) -> None:
        app = row.app
        backup = homebrew.backups_dir(self.ctx.settings.backup_path, app) / backup_stamp() / \
            app.filename

        def plan(client: FtpClient, job: TransferJob):
            job.report("Резервная копия текущей версии…")
            backup.parent.mkdir(parents=True, exist_ok=True)
            client.download_file(app.path, str(backup), cancel=job.cancel_event)
            return [], [FileOp(str(new_file), app.path, new_file.stat().st_size)]

        def finished(job: TransferJob) -> None:
            row.update_btn.set_sensitive(True)
            if job.status == JobStatus.DONE:
                self.ctx.toast(f"{row.app.display_name} обновлён до {version}")
                self.reload()
            elif job.status == JobStatus.FAILED:
                alert(self, "Ошибка обновления",
                      f"{job.error}\n\nПрежняя версия сохранена: {backup.parent}")

        self.ctx.transfers.custom(Direction.UPLOAD, f"Обновление · {app.display_name} {version}",
                                  homebrew.remote_dir(app), plan, None, finished)

    # ------------------------------------------------------------ действия меню
    def _download(self, row: AppRow) -> None:
        dest = self.ctx.settings.backup_path / "Downloads"
        dest.mkdir(parents=True, exist_ok=True)
        self.ctx.transfers.download([Source(row.app.path, False, row.app.size)], str(dest))
        self.ctx.toast(f"Скачивание в {dest}")

    def _reveal(self, row: AppRow) -> None:
        self.ctx.open_in_files(homebrew.remote_dir(row.app))

    def _project(self, row: AppRow) -> None:
        if row.release is not None and row.release.html_url:
            Gio.AppInfo.launch_default_for_uri(row.release.html_url, None)

    def _rollback(self, row: AppRow) -> None:
        backups = homebrew.list_app_backups(self.ctx.settings.backup_path, row.app)
        if not backups:
            return
        latest = backups[0]
        when = latest.parent.name.replace("_", " ")

        def do() -> None:
            self.ctx.transfers.upload([str(latest)], homebrew.remote_dir(row.app),
                                      title=f"Откат · {row.app.display_name}",
                                      on_finished=lambda j: (j.status == JobStatus.DONE and (
                                          self.ctx.toast("Предыдущая версия возвращена"),
                                          self.reload())))

        confirm(self, "Вернуть предыдущую версию?",
                f"Файл {row.app.filename} будет заменён копией от {when}.", "Вернуть", do,
                destructive=False)

    def _delete(self, row: AppRow) -> None:
        app = row.app

        def do() -> None:
            self.ctx.session.run(lambda c: c.delete_file(app.path),
                                 lambda _r: (self.ctx.toast(f"{app.display_name} удалён"),
                                             self.reload()),
                                 lambda exc: alert(self, "Не удалось удалить",
                                                   friendly_error(exc)))

        confirm(self, f"Удалить {app.display_name}?",
                f"Файл {app.path} будет удалён с консоли.", "Удалить", do)

