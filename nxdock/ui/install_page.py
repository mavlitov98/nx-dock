"""Установка игр: DBI в режиме установки по FTP.

Файлы NSP/NSZ/XCI/XCZ загружаются в корень сервера, DBI устанавливает их
по мере получения. Каждый файл — отдельная передача в общей очереди.
"""

from __future__ import annotations

import os
import re

from gi.repository import Adw, Gdk, Gtk

from ..core.transfers import JobStatus, TransferJob
from .context import AppContext
from .transfers_page import TransferRow
from .widgets import GameCover, button, choose_files, clamp, label

GAME_EXTS = (".nsp", ".nsz", ".xci", ".xcz")
_TID_RE = re.compile(r"\[([0-9A-Fa-f]{16})\]")


def find_games(paths: list[str]) -> list[str]:
    """Файлы игр из выбранных путей (папки просматриваются рекурсивно)."""
    found: list[str] = []
    for p in paths:
        if os.path.isdir(p):
            for cur, _dirs, files in os.walk(p):
                found += [os.path.join(cur, f) for f in sorted(files) if f.lower().endswith(GAME_EXTS)]
        elif p.lower().endswith(GAME_EXTS):
            found.append(p)
    return found


class InstallPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self.job_ids: set[int] = set()
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header = Gtk.Box(spacing=10)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        titles.append(label("Установка игр", ("sm-page-title",)))
        titles.append(label("DBI устанавливает файлы по мере получения — следите за экраном консоли",
                            ("sm-page-sub",), wrap=True))
        header.append(titles)
        self.cancel_btn = button("Отменить все", "process-stop-symbolic", ("sm-soft",),
                                 on_click=lambda _b: self._cancel_all())
        self.cancel_btn.set_valign(Gtk.Align.CENTER)
        header.append(self.cancel_btn)
        self.append(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_bottom(24)

        # ---- зона перетаскивания
        self.drop = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.drop.add_css_class("sm-dropzone")
        icon = Gtk.Image.new_from_icon_name("system-software-install-symbolic")
        icon.set_pixel_size(48)
        icon.add_css_class("sm-glow-blue")
        self.drop.append(icon)
        self.drop.append(label("Перетащите сюда игры", ("sm-tile-value",), xalign=0.5))
        self.drop.append(label("NSP, NSZ, XCI, XCZ — файлы или папки целиком",
                               ("sm-dim",), xalign=0.5))
        pick = button("Выбрать файлы…", "document-open-symbolic", ("sm-primary",),
                      on_click=lambda _b: self._choose())
        pick.set_halign(Gtk.Align.CENTER)
        pick.set_margin_top(6)
        self.drop.append(pick)
        content.append(self.drop)

        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect("drop", self._on_drop)
        target.connect("enter", lambda *_a: (self.drop.add_css_class("drop-hover"),
                                             Gdk.DragAction.COPY)[1])
        target.connect("leave", lambda *_a: self.drop.remove_css_class("drop-hover"))
        self.add_controller(target)

        # ---- очередь установки
        self.queue = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        content.append(self.queue)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(clamp(content, 1000))
        self.append(sw)

        ctx.transfers.connect("activity-changed", lambda *_a: self._sync())
        self._sync()

    # ------------------------------------------------------------ добавление
    def _choose(self) -> None:
        choose_files(self.get_root(), "Игры для установки", self.install,
                     [("Игры Switch", [f"*{e}" for e in GAME_EXTS] +
                       [f"*{e.upper()}" for e in GAME_EXTS])])

    def _on_drop(self, _t, value, _x, _y) -> bool:
        self.drop.remove_css_class("drop-hover")
        paths = [f.get_path() for f in value.get_files() if f.get_path()]
        self.install(paths)
        return True

    def install(self, paths: list[str]) -> None:
        if not self.ctx.session.install_ready:
            self.ctx.toast("Консоль не в режиме установки")
            return
        games = find_games(paths)
        if not games:
            self.ctx.toast("Не найдено файлов NSP, NSZ, XCI или XCZ")
            return
        for path in games:
            title = self._game_title(path)
            job = self.ctx.transfers.upload([path], self.ctx.session.install_root or "/",
                                            title=title, on_finished=self._finished)
            self.job_ids.add(job.id)
            cover = GameCover(self.ctx, self._title_id(path), title, 40, 40, "sm-cover-round")
            self.queue.prepend(TransferRow(job, subtitle=os.path.basename(path), prefix=cover))
        self._sync()

    @staticmethod
    def _title_id(path: str) -> str:
        m = _TID_RE.search(os.path.basename(path))
        return m.group(1).upper() if m else ""

    def _game_title(self, path: str) -> str:
        tid = self._title_id(path)
        return (self.ctx.name_of(tid) if tid else None) or os.path.splitext(os.path.basename(path))[0]

    # ------------------------------------------------------------ состояние
    def _finished(self, job: TransferJob) -> None:
        if self.get_mapped():
            return  # результат и так виден в очереди на этой странице
        if job.status == JobStatus.DONE:
            self.ctx.toast(f"Передано на установку: {job.title}")
        elif job.status == JobStatus.FAILED:
            self.ctx.toast(f"Ошибка установки «{job.title}»: {job.error}", 6)

    def _cancel_all(self) -> None:
        for j in self.ctx.transfers.jobs:
            if j.id in self.job_ids and j.is_active:
                j.cancel()

    def _sync(self) -> None:
        active = any(j.id in self.job_ids and j.is_active for j in self.ctx.transfers.jobs)
        self.cancel_btn.set_visible(active)
