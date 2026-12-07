"""Сохранения: резервное копирование с консоли на ПК и восстановление.

Один список игр: в строке — сохранение на консоли и кнопка копирования, под ней
раскрываются копии этой игры на ПК. Игры, которых уже нет на консоли, но копии
остались, тоже в списке.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from ..core.ftp_client import friendly_error
from ..core.mods import backup_stamp, dir_size, safe_name
from ..core.paths import human_size, plural
from ..core.saves import SaveGame, detect_sources, list_games
from ..core.transfers import JobStatus, Source, TransferJob
from .context import AppContext
from .widgets import (GameCover, button, confirm, icon_bubble, label, offline_hint,
                      open_local_folder, page_head, scrolled)

META_SUFFIX = ".backup.json"


@dataclass
class _Entry:
    """Игра в списке: сохранение на консоли и/или копии на ПК."""
    name: str
    title_id: str
    gdir: Path                      # папка копий этой игры на ПК
    game: SaveGame | None = None    # None — на консоли не найдена (или нет подключения)
    backups: list[tuple[Path, dict]] = field(default_factory=list)  # новые сверху

    @property
    def key(self) -> str:
        return self.game.path if self.game else str(self.gdir)


def _source_name(game: SaveGame) -> str:
    """«DBI · DBIsaves» → «DBI»: имя папки на сервере пользователю не нужно."""
    return game.source.title.split(" · ")[0]


def _stamp_text(name: str) -> str:
    try:
        return datetime.strptime(name, "%Y-%m-%d_%H-%M-%S").strftime("%d.%m.%Y, %H:%M")
    except ValueError:
        return name


class SavesPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.ctx = ctx
        self._loading = False
        self._loaded_once = False
        self._console: list[SaveGame] | None = None  # None — список с консоли не получен
        self._error = ""
        self._busy: set[str] = set()       # пути сохранений, которые сейчас копируются
        self._expanded: set[str] = set()   # раскрытые строки переживают перерисовку

        # Шапка внутри той же ширины, что и список: на широком окне всё на одной линии.
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for side in ("top", "bottom", "start", "end"):
            getattr(root, f"set_margin_{side}")(24)

        header, self.subtitle, actions = page_head("Сохранения")
        self.all_btn = button("Копировать все", "document-save-symbolic", ("nx-primary",),
                              tooltip="Сделать резервную копию всех сохранений на ПК",
                              on_click=lambda _b: self._backup_all())
        actions.append(self.all_btn)
        actions.append(button(icon="folder-open-symbolic", css=("flat", "circular"),
                              tooltip="Открыть папку копий на ПК",
                              on_click=lambda _b: self._open_root()))
        actions.append(button(icon="view-refresh-symbolic", css=("flat", "circular"),
                              tooltip="Обновить", on_click=lambda _b: self.reload()))
        root.append(header)

        # Нет подключения или ошибка чтения — компактная карточка над списком копий.
        self.hint = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(self.hint)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               vhomogeneous=False)
        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          halign=Gtk.Align.CENTER, margin_top=80)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        loading.append(sp)
        loading.append(label("Ищем сохранения…", ("nx-dim",), xalign=0.5))
        self.stack.add_named(loading, "loading")
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, valign=Gtk.Align.START)
        self.list.add_css_class("boxed-list")
        self.stack.add_named(self.list, "list")
        empty = Adw.StatusPage(
            icon_name="document-save-symbolic", title="Сохранения не найдены",
            description="DBI показывает сохранения по FTP не во всех версиях. Установите JKSV "
                        "или Checkpoint и сделайте в них копию на SD-карту — она появится здесь.")
        empty.add_css_class("compact")
        self.stack.add_named(empty, "empty")
        root.append(self.stack)

        self.append(scrolled(root))

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._on_state()

    # ================================================================ состояние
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
                return
        else:
            self._loaded_once = False
            self._console = None
        self._render()

    def on_shown(self) -> None:
        if self.ctx.session.sd_ready and not self._loaded_once:
            self.reload()
        else:
            self._render()  # копии на ПК могли измениться

    def reload(self) -> None:
        if not self.ctx.session.sd_ready:
            self._console = None
            self._render()
            return
        if self._loading:
            return
        self._loading = True
        self._error = ""
        if self._console is None:
            self.hint.set_visible(False)
            self.stack.set_visible(True)
            self.stack.set_visible_child_name("loading")
        sd_root = self.ctx.session.sd_root

        def work(client) -> list[SaveGame]:
            games: list[SaveGame] = []
            for src in detect_sources(client, sd_root):
                try:
                    games += list_games(client, src, self.ctx.name_of)
                except Exception:  # noqa: BLE001 - один источник не мешает остальным
                    pass
            return games

        def done(games: list[SaveGame]) -> None:
            self._loading = False
            self._loaded_once = True
            self._console = games
            self._render()

        def fail(exc: BaseException) -> None:
            self._loading = False
            self._console = None
            self._error = friendly_error(exc)
            self._render()

        self.ctx.session.run(work, done, fail)

    # ================================================================ список
    def _identify(self, name: str, known_tid: str = "") -> tuple[str, str]:
        """(название, Title ID). Без Title ID ищем игру в базе по названию папки:
        так у сохранения из JKSV и из DBI одно название и обложка."""
        if known_tid:
            return name, known_tid
        info = self.ctx.titledb.find_by_name(name)
        return (info.name, info.title_id) if info else (name, "")

    def _entries(self) -> list[_Entry]:
        entries: list[_Entry] = []
        by_path: dict[str, _Entry] = {}
        by_dir: dict[Path, _Entry] = {}
        for g in self._console or []:
            e = _Entry(*self._identify(g.name, g.title_id), self.root / safe_name(g.name), g)
            entries.append(e)
            by_path[g.path] = e
            by_dir.setdefault(e.gdir, e)

        gdirs = sorted(p for p in self.root.iterdir() if p.is_dir()) if self.root.is_dir() else []
        for gdir in gdirs:
            for b in sorted((p for p in gdir.iterdir() if p.is_dir()), reverse=True):
                meta = self._meta(gdir, b)
                # Копия относится к сохранению, из которого сделана; старые копии без
                # сведений о пути — к игре с той же папкой.
                e = by_path.get(meta.get("remote_path", "")) or by_dir.get(gdir)
                if e is None:
                    name = meta.get("name") or gdir.name
                    e = _Entry(*self._identify(name, meta.get("title_id", "")), gdir)
                    entries.append(e)
                    by_dir[gdir] = e
                e.backups.append((b, meta))
        for e in entries:
            e.backups.sort(key=lambda bm: bm[0].name, reverse=True)
        entries.sort(key=lambda e: (e.name.lower(), e.game is None,
                                    _source_name(e.game) if e.game else ""))
        return entries

    def _render(self) -> None:
        connected = self.ctx.session.sd_ready
        entries = self._entries()

        # ---- подсказка над списком
        while (c := self.hint.get_first_child()) is not None:
            self.hint.remove(c)
        if self._error:
            self.hint.append(self._error_hint(self._error))
        elif not connected:
            self.hint.append(offline_hint(
                self.ctx, "Копии на ПК доступны и без подключения, а скопировать или "
                          "восстановить сохранение можно после него"))
        self.hint.set_visible(self.hint.get_first_child() is not None)

        # ---- сводка и кнопки
        on_console = len(self._console or [])
        copies = sum(len(e.backups) for e in entries)
        parts = []
        if self._console is not None:
            parts.append(f"{plural(on_console, 'игра', 'игры', 'игр')} на консоли")
        parts.append(f"{plural(copies, 'копия', 'копии', 'копий')} на ПК" if copies
                     else "копий на ПК пока нет")
        text = " · ".join(parts)
        self.subtitle.set_text(text[:1].upper() + text[1:])
        self.all_btn.set_visible(on_console > 0)
        self.all_btn.set_sensitive(any(g.path not in self._busy for g in self._console or []))

        # ---- строки
        self.list.remove_all()
        for e in entries:
            self.list.append(self._row(e))
        if entries:
            self.stack.set_visible(True)
            self.stack.set_visible_child_name("list")
        elif self._console is not None:
            self.stack.set_visible(True)
            self.stack.set_visible_child_name("empty")
        else:
            self.stack.set_visible(False)  # нет подключения и копий — хватает подсказки

    def _row(self, e: _Entry) -> Gtk.Widget:
        bits = []
        if e.game is not None:
            bits.append(_source_name(e.game))
        elif self._console is not None:
            bits.append("Нет на консоли")
        if e.backups:
            bits.append(f"{plural(len(e.backups), 'копия', 'копии', 'копий')}, "
                        f"последняя {_stamp_text(e.backups[0][0].name)}")
        else:
            bits.append("Копий на ПК нет")
        title = GLib.markup_escape_text(e.name)
        subtitle = GLib.markup_escape_text(" · ".join(bits))

        # Все строки раскрываются — так кнопки у всех стоят в одном столбце.
        row = Adw.ExpanderRow(title=title, subtitle=subtitle)
        for b, meta in e.backups:
            row.add_row(self._backup_row(e, b, meta))
        if not e.backups:
            hint = Adw.ActionRow(title="Копий пока нет",
                                 subtitle="Нажмите «Резервная копия», чтобы сохранить "
                                          "текущее состояние игры на ПК"
                                 if e.game else "")
            hint.add_css_class("dim-label")
            hint.add_prefix(self._indent())
            row.add_row(hint)
        row.set_expanded(e.key in self._expanded)
        row.connect("notify::expanded", lambda r, _p, k=e.key: (
            self._expanded.add(k) if r.get_expanded() else self._expanded.discard(k)))
        row.set_subtitle_lines(1)
        row.add_prefix(GameCover(self.ctx, e.title_id, e.name, 44, 44, "nx-cover-round"))

        if e.game is not None:
            game = e.game
            busy = game.path in self._busy
            copy_btn = button("Копируется…" if busy else "Резервная копия",
                              "document-save-symbolic", ("nx-soft",),
                              tooltip=f"Скопировать сохранение на ПК ({game.path})",
                              on_click=lambda _b: self.backup(game))
            copy_btn.set_sensitive(not busy)
            files_btn = button(icon="folder-symbolic", css=("flat", "circular"),
                               tooltip="Открыть на консоли в «Файлах»",
                               on_click=lambda _b: self._open_remote(game.path))
            # ExpanderRow ставит каждый следующий суффикс левее предыдущего.
            for w in (files_btn, copy_btn):
                w.set_valign(Gtk.Align.CENTER)
                row.add_suffix(w)
        return row

    def _backup_row(self, e: _Entry, b: Path, meta: dict) -> Gtk.Widget:
        sub = human_size(dir_size(b))
        if meta.get("source_title"):
            sub += f" · {meta['source_title'].split(' · ')[0]}"
        row = Adw.ActionRow(title=_stamp_text(b.name), subtitle=GLib.markup_escape_text(sub))
        row.add_prefix(self._indent("document-save-symbolic"))
        remote = meta.get("remote_path") or (e.game.path if e.game else "")
        restore = button("Восстановить", "document-send-symbolic", ("flat",),
                         tooltip=f"Загрузить копию в {remote}" if remote
                         else "Неизвестно, куда восстанавливать: копия без сведений о папке",
                         on_click=lambda _b: self._restore(b, remote, e.name))
        restore.set_sensitive(bool(remote))
        open_btn = button(icon="folder-open-symbolic", css=("flat", "circular"),
                          tooltip="Открыть копию на ПК",
                          on_click=lambda _b: open_local_folder(str(b)))
        delete = button(icon="user-trash-symbolic", css=("flat", "circular"),
                        tooltip="Удалить копию", on_click=lambda _b: self._delete_backup(b))
        for w in (restore, open_btn, delete):
            w.set_valign(Gtk.Align.CENTER)
            row.add_suffix(w)
        return row

    @staticmethod
    def _indent(icon: str = "") -> Gtk.Widget:
        """Место под обложку: строки копий начинаются вровень с названием игры."""
        box = Gtk.CenterBox(hexpand=False)
        box.set_size_request(44, -1)
        if icon:
            img = Gtk.Image.new_from_icon_name(icon)
            img.add_css_class("dim-label")
            box.set_center_widget(img)
        return box

    @staticmethod
    def _meta(gdir: Path, backup: Path) -> dict:
        try:
            return json.loads((gdir / (backup.name + META_SUFFIX)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _error_hint(self, msg: str) -> Gtk.Widget:
        box = Gtk.Box(spacing=14)
        box.add_css_class("nx-offline-hint")
        box.append(icon_bubble("dialog-error-symbolic", "red"))
        t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        t.append(label("Не удалось прочитать сохранения на консоли", ("heading",)))
        t.append(label(msg, ("nx-dim", "caption"), wrap=True))
        box.append(t)
        retry = button("Повторить", "view-refresh-symbolic", ("nx-soft",),
                       on_click=lambda _b: self.reload())
        retry.set_valign(Gtk.Align.CENTER)
        box.append(retry)
        return box

    def _open_remote(self, path: str) -> None:
        win = self.ctx.window
        if win is not None:
            win.show_page("files")
            win.files_page.remote.navigate(path)

    # ================================================================ действия
    def _backup_all(self) -> None:
        for g in self._console or []:
            if g.path not in self._busy:
                self.backup(g)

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
            self._busy.discard(game.path)
            if job.status == JobStatus.DONE:
                (dest / (stamp + META_SUFFIX)).write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                self.ctx.toast(f"Сохранение «{game.name}» скопировано на ПК")
            else:
                shutil.rmtree(dest / stamp, ignore_errors=True)
                if job.status == JobStatus.FAILED:
                    self.ctx.toast(f"Ошибка резервного копирования: {job.error}", 6)
            self._render()

        self._busy.add(game.path)
        self.ctx.transfers.download([Source(game.path, True)], str(dest),
                                    title=f"Резервная копия сохранения · {game.name}",
                                    on_finished=finished, rename_to=stamp)
        self._render()

    def _restore(self, b: Path, remote: str, name: str) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        items = [str(p) for p in sorted(b.iterdir())]

        def start() -> None:
            def finished(job: TransferJob) -> None:
                if job.status == JobStatus.DONE:
                    self.ctx.toast(f"Сохранение «{name}» загружено на консоль")
                elif job.status == JobStatus.FAILED:
                    self.ctx.toast(f"Ошибка: {job.error}", 6)

            self.ctx.transfers.upload(items, remote, title=f"Восстановление · {name}",
                                      on_finished=finished)

        confirm(self, "Восстановить сохранение?",
                f"Копия от {_stamp_text(b.name)} будет загружена в {remote}. Файлы с теми же "
                "именами будут заменены. Перед восстановлением закройте игру на консоли.",
                "Восстановить", start, destructive=False)

    def _delete_backup(self, b: Path) -> None:
        gdir = b.parent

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
            self._render()

        confirm(self, "Удалить резервную копию?",
                f"Копия от {_stamp_text(b.name)} будет удалена с ПК.", "Удалить", do)
