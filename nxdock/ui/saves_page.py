"""Сохранения: резервное копирование с консоли на ПК и восстановление."""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from ..core.ftp_client import friendly_error
from ..core.mods import backup_stamp, dir_size, safe_name
from ..core.paths import human_size
from ..core.saves import SaveGame, SaveSource, detect_sources, list_games
from ..core.tasks import run_async
from ..core.transfers import JobStatus, Source, TransferJob
from .context import AppContext
from .widgets import (GameCover, button, choose_folder, clamp, confirm, disconnected_status, label,
                      open_local_folder, section_title)

META_SUFFIX = ".backup.json"


class SavesPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self._loading = False
        self._loaded_once = False
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header = Gtk.Box(spacing=12)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        titles.append(label("Сохранения", ("sm-page-title",)))
        titles.append(label("Резервные копии сохранений DBI, JKSV и Checkpoint. "
                            "Копии хранятся на ПК и восстанавливаются в исходную папку.",
                            ("sm-page-sub",), wrap=True))
        header.append(titles)
        header.append(button("Открыть папку копий", "folder-open-symbolic", ("sm-soft",),
                             on_click=lambda _b: self._open_root()))
        header.append(button(icon="view-refresh-symbolic", css=("flat", "circular"),
                             tooltip="Обновить", on_click=lambda _b: self.reload()))
        for w in list(header)[1:]:
            w.set_valign(Gtk.Align.CENTER)
        self.append(header)

        self.view_stack = Adw.ViewStack(vexpand=True)
        switcher = Adw.InlineViewSwitcher(stack=self.view_stack, halign=Gtk.Align.START)
        switcher.add_css_class("round")
        self.append(switcher)

        # ---- на консоли
        self.console_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.console_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.console_box.set_margin_bottom(24)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(clamp(self.console_box, 1000))
        self.console_stack.add_named(sw, "list")
        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        loading.append(sp)
        loading.append(label("Ищем сохранения…", ("sm-dim",), xalign=0.5))
        self.console_stack.add_named(loading, "loading")
        self.console_stack.add_named(disconnected_status(ctx), "offline")
        self.no_sources = Adw.StatusPage(
            icon_name="document-save-symbolic", title="Сохранения не найдены",
            description="DBI показывает сохранения в FTP только в некоторых версиях. "
                        "Установите JKSV или Checkpoint, сделайте в них резервную копию на SD-карту — "
                        "и она появится здесь для переноса на ПК.")
        self.console_stack.add_named(self.no_sources, "none")
        self.error = Adw.StatusPage(icon_name="dialog-error-symbolic", title="Ошибка")
        self.console_stack.add_named(self.error, "error")
        self.view_stack.add_titled_with_icon(self.console_stack, "console", "На консоли",
                                             "drive-removable-media-symbolic")

        # ---- на ПК
        self.local_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.local_box.set_margin_bottom(24)
        sw2 = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw2.set_child(clamp(self.local_box, 1000))
        self.view_stack.add_titled_with_icon(sw2, "local", "Копии на ПК", "computer-symbolic")
        self.append(self.view_stack)

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._on_state()
        self.fill_local()

    @property
    def root(self) -> Path:
        return self.ctx.settings.backup_path / "Saves"

    def _open_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        open_local_folder(str(self.root))

    def _on_state(self) -> None:
        if self.ctx.session.sd_ready:
            if self.get_mapped():
                self.reload()
        else:
            self._loaded_once = False
            self.console_stack.set_visible_child_name("offline")

    def on_shown(self) -> None:
        self.fill_local()
        stale = self.console_stack.get_visible_child_name() == "offline"
        if self.ctx.session.sd_ready and (not self._loaded_once or stale):
            self.reload()

    # ================================================================ консоль
    def reload(self) -> None:
        self.fill_local()
        if not self.ctx.session.sd_ready:
            self.console_stack.set_visible_child_name("offline")
            return
        if self._loading:
            return
        self._loading = True
        self.console_stack.set_visible_child_name("loading")
        sd_root = self.ctx.session.sd_root

        def work(client) -> list[tuple[SaveSource, list[SaveGame]]]:
            result = []
            for src in detect_sources(client, sd_root):
                try:
                    games = list_games(client, src, self.ctx.name_of)
                except Exception:  # noqa: BLE001
                    games = []
                result.append((src, games))
            return result

        def done(result) -> None:
            self._loading = False
            self._loaded_once = True
            self._fill_console(result)

        def fail(exc: BaseException) -> None:
            self._loading = False
            self.error.set_description(friendly_error(exc))
            self.console_stack.set_visible_child_name("error")

        self.ctx.session.run(work, done, fail)

    def _fill_console(self, result) -> None:
        while (c := self.console_box.get_first_child()) is not None:
            self.console_box.remove(c)
        if not result:
            self.console_stack.set_visible_child_name("none")
            return
        for src, games in result:
            head = Gtk.Box(spacing=8)
            head.append(section_title(src.title))
            head.append(label(f"· {len(games)}", ("sm-dim", "caption")))
            self.console_box.append(head)
            lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lst.add_css_class("boxed-list")
            if not games:
                lst.append(Adw.ActionRow(title="Пусто", subtitle=src.path))
            for g in games:
                lst.append(self._console_row(g))
            self.console_box.append(lst)
        self.console_stack.set_visible_child_name("list")

    def _console_row(self, game: SaveGame) -> Gtk.Widget:
        row = Adw.ActionRow(title=GLib.markup_escape_text(game.name),
                            subtitle=GLib.markup_escape_text(
                                (game.title_id + " · " if game.title_id else "") + game.path))
        row.set_subtitle_lines(1)
        row.add_prefix(GameCover(self.ctx, game.title_id, game.name, 44, 44, "sm-cover-round"))
        b1 = button("Бэкап на ПК", "document-save-symbolic", ("suggested-action",),
                    on_click=lambda _b: self.backup(game))
        b3 = button(icon="folder-symbolic", css=("flat",), tooltip="Открыть в Файлах",
                    on_click=lambda _b: self._open_remote(game.path))
        for b in (b1, b3):
            b.set_valign(Gtk.Align.CENTER)
            row.add_suffix(b)
        return row

    def _open_remote(self, path: str) -> None:
        win = self.ctx.window
        if win is not None:
            win.show_page("files")
            win.files_page.remote.navigate(path)

    def backup(self, game: SaveGame) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        stamp = backup_stamp()
        dest = self.root / safe_name(game.name)
        dest.mkdir(parents=True, exist_ok=True)
        meta = {"name": game.name, "title_id": game.title_id, "remote_path": game.path,
                "source": game.source.key, "source_title": game.source.title,
                "created": datetime.now().isoformat(timespec="seconds")}

        def finished(job: TransferJob) -> None:
            if job.status == JobStatus.DONE:
                (dest / (stamp + META_SUFFIX)).write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                self.ctx.toast(f"Сохранение «{game.name}» скопировано на ПК")
            else:
                shutil.rmtree(dest / stamp, ignore_errors=True)
                if job.status == JobStatus.FAILED:
                    self.ctx.toast(f"Ошибка резервного копирования: {job.error}", 6)
            self.fill_local()

        self.ctx.transfers.download([Source(game.path, True)], str(dest),
                                    title=f"Бэкап сохранения · {game.name}", on_finished=finished,
                                    rename_to=stamp)
        self.ctx.toast("Резервное копирование добавлено в очередь")

    def _start_upload(self, items: list[str], remote: str, name: str) -> None:
        def finished(job: TransferJob) -> None:
            if job.status == JobStatus.DONE:
                self.ctx.toast(f"Сохранение «{name}» загружено на консоль")
            elif job.status == JobStatus.FAILED:
                self.ctx.toast(f"Ошибка: {job.error}", 6)

        self.ctx.transfers.upload(items, remote, title=f"Восстановление · {name}",
                                  on_finished=finished)
        self.ctx.toast("Загрузка добавлена в очередь")

    # ================================================================ ПК
    def fill_local(self) -> None:
        while (c := self.local_box.get_first_child()) is not None:
            self.local_box.remove(c)
        games = sorted((p for p in self.root.iterdir() if p.is_dir()), key=lambda p: p.name.lower()) \
            if self.root.is_dir() else []
        if not games:
            st = Adw.StatusPage(icon_name="folder-documents-symbolic", title="Копий пока нет",
                                description=f"Резервные копии сохраняются в {self.root}")
            self.local_box.append(st)
            return
        lst = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lst.add_css_class("boxed-list")
        for gdir in games:
            backups = sorted((p for p in gdir.iterdir() if p.is_dir()), reverse=True)
            meta0 = self._meta(gdir, backups[0]) if backups else {}
            exp = Adw.ExpanderRow(title=GLib.markup_escape_text(gdir.name),
                                  subtitle=f"Копий: {len(backups)}")
            exp.add_prefix(GameCover(self.ctx, meta0.get("title_id", ""), gdir.name, 44, 44,
                                     "sm-cover-round"))
            for b in backups:
                exp.add_row(self._backup_row(gdir, b))
            lst.append(exp)
        self.local_box.append(lst)

    @staticmethod
    def _meta(gdir: Path, backup: Path) -> dict:
        try:
            return json.loads((gdir / (backup.name + META_SUFFIX)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _backup_row(self, gdir: Path, b: Path) -> Gtk.Widget:
        meta = self._meta(gdir, b)
        try:
            when = datetime.strptime(b.name, "%Y-%m-%d_%H-%M-%S").strftime("%d.%m.%Y, %H:%M")
        except ValueError:
            when = b.name
        sub = human_size(dir_size(b))
        if meta.get("source_title"):
            sub += f" · {meta['source_title']}"
        row = Adw.ActionRow(title=when, subtitle=GLib.markup_escape_text(sub))
        restore = button("Восстановить", "document-send-symbolic", ("flat",),
                         tooltip=f"Загрузить в {meta.get('remote_path', '—')}",
                         on_click=lambda _b: self._restore(b, meta))
        restore.set_sensitive(bool(meta.get("remote_path")))
        open_btn = button(icon="folder-open-symbolic", css=("flat",), tooltip="Открыть",
                          on_click=lambda _b: open_local_folder(str(b)))
        delete = button(icon="user-trash-symbolic", css=("flat",), tooltip="Удалить копию",
                        on_click=lambda _b: self._delete_backup(gdir, b))
        for w in (restore, open_btn, delete):
            w.set_valign(Gtk.Align.CENTER)
            row.add_suffix(w)
        return row

    def _restore(self, b: Path, meta: dict) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        remote = meta["remote_path"]
        items = [str(p) for p in sorted(b.iterdir())]
        name = meta.get("name", b.parent.name)
        confirm(self, "Восстановить сохранение?",
                f"Файлы копии будут загружены в {remote}. Текущие файлы с теми же именами будут "
                "заменены. Перед восстановлением закройте игру на консоли.",
                "Восстановить", lambda: self._start_upload(items, remote, name), destructive=False)

    def _delete_backup(self, gdir: Path, b: Path) -> None:
        def do() -> None:
            shutil.rmtree(b, ignore_errors=True)
            try:
                (gdir / (b.name + META_SUFFIX)).unlink()
            except OSError:
                pass
            try:
                gdir.rmdir()  # удалится, только если пустая
            except OSError:
                pass
            self.fill_local()

        confirm(self, "Удалить резервную копию?", f"Копия «{b.name}» будет удалена с ПК.",
                "Удалить", do)
