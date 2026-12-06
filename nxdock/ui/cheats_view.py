"""Читы игры: список по Build ID, включение отдельных читов (toggles.txt), импорт."""

from __future__ import annotations

import os
from typing import Callable

from gi.repository import Adw, GLib, Gtk

from ..core import cheats
from ..core.cheats import CheatFile
from ..core.ftp_client import FtpClient, friendly_error
from ..core.paths import rjoin
from .context import AppContext
from .widgets import alert, button, choose_files, confirm, label, prompt_text, section_title, tag

SAVE_DELAY_MS = 600


class CheatsView(Gtk.Box):
    def __init__(self, ctx: AppContext, title_id: str, cheats_dir: Callable[[], str],
                 on_changed: Callable[[], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.ctx = ctx
        self.title_id = title_id
        self.cheats_dir = cheats_dir
        self.on_changed = on_changed
        self.files: list[CheatFile] = []
        self.toggles: dict[str, bool] = {}
        self._switches: list[tuple[str, Adw.SwitchRow]] = []
        self._save_id = 0
        self._loading = False

        actions = Gtk.Box(spacing=8)
        actions.append(button("Из базы…", "folder-download-symbolic", ("suggested-action",),
                              tooltip="Скачать читы для этой игры из switch-cheats-db",
                              on_click=lambda _b: self._catalog()))
        actions.append(button("Свой файл…", "list-add-symbolic", ("nx-soft",),
                              tooltip="Загрузить файл читов .txt с компьютера",
                              on_click=lambda _b: self._choose()))
        self.append(actions)

        bar = Gtk.Box(spacing=8)
        self.summary = label("", ("nx-dim",), ellipsize=True)
        self.summary.set_hexpand(True)
        bar.append(self.summary)
        self.all_on = button("Включить все", css=("flat",), on_click=lambda _b: self._set_all(True))
        self.all_off = button("Выключить все", css=("flat",),
                              on_click=lambda _b: self._set_all(False))
        bar.append(self.all_on)
        bar.append(self.all_off)
        self.append(bar)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.stack.add_named(self.list_box, "list")
        empty = Adw.StatusPage(
            icon_name="input-gaming-symbolic", title="Читов нет",
            description="Скачайте читы кнопкой «Из базы…» или загрузите свой файл .txt.")
        empty.add_css_class("compact")
        self.stack.add_named(empty, "empty")
        sp = Adw.Spinner()
        sp.set_size_request(32, 32)
        self.stack.add_named(sp, "loading")
        self.append(self.stack)
        self.append(label("Atmosphère применяет выбор при следующем запуске игры. Мастер-коды "
                          "{в фигурных скобках} включены всегда.", ("nx-dim", "caption"),
                          wrap=True))

    # ------------------------------------------------------------ загрузка
    def reload(self) -> None:
        if not self.ctx.session.sd_ready or self._loading:
            return
        self._loading = True
        if not self.files:
            self.stack.set_visible_child_name("loading")
        path = self.cheats_dir()

        def work(c: FtpClient) -> tuple[list[CheatFile], dict[str, bool]]:
            try:
                entries = c.list_dir(path)
            except Exception as exc:  # noqa: BLE001
                if "550" in str(exc):
                    return [], {}
                raise
            files: list[CheatFile] = []
            toggles: dict[str, bool] = {}
            for e in entries:
                if e.is_dir or not e.name.lower().endswith(".txt"):
                    continue
                text = cheats.decode(c.read_bytes(e.path, 1024 * 1024))
                if e.name.lower() == cheats.TOGGLES_FILE:
                    toggles = cheats.parse_toggles(text)
                else:
                    files.append(CheatFile(e.name[:-4].upper(), e.path, cheats.parse_cheats(text)))
            return files, toggles

        def done(res: tuple[list[CheatFile], dict[str, bool]]) -> None:
            self._loading = False
            self.files, self.toggles = res
            self._fill()

        def fail(exc: BaseException) -> None:
            self._loading = False
            self.summary.set_text(f"Не удалось прочитать читы: {friendly_error(exc)}")

        self.ctx.session.run(work, done, fail)

    @property
    def count(self) -> int:
        return sum(len(f.toggleable) for f in self.files)

    def _fill(self) -> None:
        while (c := self.list_box.get_first_child()) is not None:
            self.list_box.remove(c)
        self._switches.clear()
        total = self.count
        self.all_on.set_visible(total > 1)
        self.all_off.set_visible(total > 1)
        if not self.files:
            self.summary.set_text("Читы хранятся в atmosphere/contents/<Title ID>/cheats")
            self.stack.set_visible_child_name("empty")
            return
        on = sum(1 for f in self.files for c in f.toggleable if self.toggles.get(c.name, True))
        self.summary.set_text(f"Включено {on} из {total}")
        for f in self.files:
            head = Gtk.Box(spacing=8)
            head.append(section_title(f"Build ID {f.build_id}"))
            spacer = Gtk.Box(hexpand=True)
            head.append(spacer)
            head.append(button(icon="user-trash-symbolic", css=("flat", "circular"),
                               tooltip="Удалить файл читов",
                               on_click=lambda _b, f=f: self._delete(f)))
            self.list_box.append(head)
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.add_css_class("boxed-list")
            for cheat in f.cheats:
                if cheat.master:
                    row = Adw.ActionRow(title=GLib.markup_escape_text(cheat.name))
                    row.add_suffix(tag("Мастер-код", "yellow"))
                else:
                    row = Adw.SwitchRow(title=GLib.markup_escape_text(cheat.name),
                                        active=self.toggles.get(cheat.name, True))
                    row.connect("notify::active", self._on_toggle, cheat.name)
                    self._switches.append((cheat.name, row))
                row.set_subtitle(f"{len(cheat.lines)} строк кода")
                lb.append(row)
            if not f.cheats:
                lb.append(Adw.ActionRow(title="В файле нет читов",
                                        subtitle="Файл пуст или в неизвестном формате"))
            self.list_box.append(lb)
        self.stack.set_visible_child_name("list")

    # ------------------------------------------------------------ переключение
    def _on_toggle(self, row: Adw.SwitchRow, _p, name: str) -> None:
        self.toggles[name] = row.get_active()
        # Одноимённые читы в разных Build ID — одна запись в toggles.txt.
        for n, other in self._switches:
            if n == name and other is not row and other.get_active() != row.get_active():
                other.set_active(row.get_active())
        on = sum(1 for f in self.files for c in f.toggleable if self.toggles.get(c.name, True))
        self.summary.set_text(f"Включено {on} из {self.count}")
        self._schedule_save()

    def _set_all(self, value: bool) -> None:
        for _n, row in self._switches:
            row.set_active(value)

    def _schedule_save(self) -> None:
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(SAVE_DELAY_MS, self._save)

    def _save(self) -> bool:
        self._save_id = 0
        names = [c.name for f in self.files for c in f.toggleable]
        data = cheats.render_toggles({n: self.toggles.get(n, True) for n in dict.fromkeys(names)})
        path = rjoin(self.cheats_dir(), cheats.TOGGLES_FILE)
        self.ctx.session.run(lambda c: c.write_bytes(path, data.encode("utf-8")), None,
                             lambda exc: self.ctx.toast(
                                 f"Не удалось сохранить выбор читов: {friendly_error(exc)}", 5))
        return False

    # ------------------------------------------------------------ импорт / удаление
    def _catalog(self) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        from .cheats_catalog import CheatsCatalog
        CheatsCatalog(self.ctx, self.title_id, self.cheats_dir(),
                      lambda: (self.reload(), self.on_changed())).present(self)

    def _choose(self) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        choose_files(self.get_root(), "Файлы читов", self._import,
                     [("Читы (.txt)", ["*.txt", "*.TXT"])])

    def _import(self, paths: list[str]) -> None:
        pending = list(paths)

        def next_file() -> None:
            if not pending:
                return
            path = pending.pop(0)
            try:
                with open(path, "rb") as fh:
                    text = cheats.decode(fh.read(1024 * 1024))
            except OSError as exc:
                alert(self, "Не удалось прочитать файл", str(exc))
                return
            if not cheats.parse_cheats(text):
                alert(self, "Это не файл читов",
                      f"В {os.path.basename(path)} нет читов в формате Atmosphère "
                      "([Название] и строки кода).")
                next_file()
                return
            bid = cheats.build_id_from_filename(os.path.basename(path))
            if bid:
                self._upload(text, bid, next_file)
            else:
                prompt_text(self, "Build ID версии игры",
                            f"В имени {os.path.basename(path)} нет Build ID. Его можно узнать "
                            "на сайте с читами или в оверлее EdiZon/Breeze (16 символов 0–9, A–F).",
                            "", "Добавить", lambda v: self._upload(text, v.upper(), next_file),
                            lambda v: None if cheats.is_build_id(v) else "Нужно 16 символов 0–9, A–F")

        next_file()

    def _upload(self, text: str, bid: str, then: Callable[[], None]) -> None:
        base = self.cheats_dir()
        target = rjoin(base, f"{bid}.txt")
        exists = any(f.build_id == bid for f in self.files)

        def work(c: FtpClient) -> None:
            c.makedirs(base)
            c.write_bytes(target, text.encode("utf-8"))

        def do() -> None:
            self.ctx.session.run(work, lambda _r: (self.ctx.toast(f"Читы для {bid} добавлены"),
                                                   self.reload(), self.on_changed(), then()),
                                 lambda exc: alert(self, "Не удалось загрузить читы",
                                                   friendly_error(exc)))

        if exists:
            confirm(self, "Заменить файл читов?", f"Читы для Build ID {bid} уже есть на консоли.",
                    "Заменить", do)
        else:
            do()

    def _delete(self, f: CheatFile) -> None:
        def do() -> None:
            self.ctx.session.run(lambda c: c.delete_file(f.path),
                                 lambda _r: (self.reload(), self.on_changed()),
                                 lambda exc: alert(self, "Не удалось удалить",
                                                   friendly_error(exc)))

        confirm(self, "Удалить читы?", f"Файл {f.build_id}.txt будет удалён с консоли.",
                "Удалить", do)
