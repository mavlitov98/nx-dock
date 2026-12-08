"""Двухпанельный файловый менеджер: ПК ⇄ SD-карта Switch."""

from __future__ import annotations

import os

from gi.repository import Gtk

from ..core.paths import IS_WINDOWS, plural, rnorm
from ..core.transfers import Direction, Source, TransferJob, JobStatus
from .context import AppContext
from .file_pane import FileItem, LocalPane, RemotePane
from .widgets import button, label


class FilesPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.ctx = ctx
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(18)

        header = Gtk.Box(spacing=12)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        titles.append(label("Файлы", ("nx-page-title",)))
        titles.append(label("Перетаскивайте файлы между панелями или из "
                            + ("Проводника" if IS_WINDOWS else "«Файлов» Ubuntu"),
                            ("nx-page-sub",), wrap=True))
        header.append(titles)
        self.append(header)

        self.local = LocalPane(ctx)
        self.remote = RemotePane(ctx)

        self.local.on_transfer = self._upload_items
        self.remote.on_transfer = self._download_items
        self.remote.on_drop_paths = self._upload_paths
        self.local.on_drop_remote = self._download_sources

        self.rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                            valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        self.rail.add_css_class("nx-transfer-rail")
        self.up_btn = button(icon="go-next-symbolic", css=("suggested-action",),
                             tooltip="Загрузить выбранное на Switch (F5 в левой панели)",
                             on_click=lambda _b: self.local.request_transfer())
        self.down_btn = button(icon="go-previous-symbolic", css=("nx-soft",),
                               tooltip="Скачать выбранное на ПК (F5 в правой панели)",
                               on_click=lambda _b: self.remote.request_transfer())
        self.rail.append(self.up_btn)
        self.rail.append(self.down_btn)

        # SizeGroup уравнивает панели: иначе ширина зависела бы от числа кнопок в шапке.
        self._size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        self._size_group.add_widget(self.local)
        self._size_group.add_widget(self.remote)
        self.panes = Gtk.Box(spacing=10, vexpand=True, homogeneous=False)
        self.panes.append(self.local)
        self.panes.append(self.rail)
        self.panes.append(self.remote)
        self.append(self.panes)

        ctx.transfers.connect("job-finished", self._on_job_finished)

    def apply_narrow(self, narrow: bool) -> None:
        """Вертикальная раскладка для узкого окна."""
        self.panes.set_orientation(Gtk.Orientation.VERTICAL if narrow else Gtk.Orientation.HORIZONTAL)
        self.rail.set_orientation(Gtk.Orientation.HORIZONTAL if narrow else Gtk.Orientation.VERTICAL)
        self.up_btn.set_icon_name("go-down-symbolic" if narrow else "go-next-symbolic")
        self.down_btn.set_icon_name("go-up-symbolic" if narrow else "go-previous-symbolic")

    # ---- передачи
    def _upload_items(self, items: list[FileItem]) -> None:
        self._upload_paths([i.path for i in items], self.remote.path)

    def _upload_paths(self, paths: list[str], remote_dir: str) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        self.ctx.transfers.upload(paths, remote_dir)
        self.ctx.toast(f"В очереди на Switch: {plural(len(paths), 'объект', 'объекта', 'объектов')}")

    def _download_items(self, items: list[FileItem]) -> None:
        self._download_sources([Source(i.path, i.is_dir, i.size) for i in items], self.local.path)

    def _download_sources(self, sources: list[Source], local_dir: str) -> None:
        probe = local_dir
        while probe and not os.path.exists(probe):
            probe = os.path.dirname(probe)
        if not probe or not os.access(probe, os.W_OK):
            self.ctx.toast("Нет прав на запись в эту папку")
            return
        self.ctx.transfers.download(sources, local_dir)
        self.ctx.toast(f"В очереди на скачивание: {plural(len(sources), 'объект', 'объекта', 'объектов')}")

    def _on_job_finished(self, _m, job: TransferJob) -> None:
        if job.status not in (JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED):
            return
        if job.direction == Direction.UPLOAD:
            if rnorm(job.dest_dir) == self.remote.path or self.remote.path.startswith(rnorm(job.dest_dir)):
                self.remote.refresh()
        else:
            if os.path.abspath(job.dest_dir) == self.local.path:
                self.local.refresh()
