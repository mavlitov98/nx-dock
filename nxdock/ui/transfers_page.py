"""Очередь передач: прогресс, скорость, отмена."""

from __future__ import annotations

from gi.repository import Adw, Gtk

from ..core.paths import human_eta, plural, human_size, human_speed
from ..core.transfers import Direction, JobStatus, STATUS_LABELS, TransferJob
from .context import AppContext
from .widgets import button, icon_bubble, label


MAX_FILE_LIST = 50  # больше файлов (бэкап SD) — без раскрывающегося списка


class _FileLine(Gtk.Box):
    """Строка файла в раскрытой передаче: имя, прогресс, процент."""

    def __init__(self, name: str, size: int):
        super().__init__(spacing=12)
        self.add_css_class("nx-transfer-file")
        self.name = label(name, ("caption",), ellipsize=True)
        self.name.set_hexpand(True)
        self.name.set_tooltip_text(name)
        self.append(self.name)
        self.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        self.bar.set_size_request(140, -1)
        self.append(self.bar)
        self.pct = label("", ("nx-dim", "caption", "numeric"), xalign=1)
        self.pct.set_size_request(96, -1)
        self.append(self.pct)
        self.size = size

    def update(self, frac: float, active: bool) -> None:
        self.bar.set_fraction(frac)
        if frac >= 1:
            self.pct.set_text("готово")
        elif active:
            self.pct.set_text(f"{int(frac * 100)}%")
        else:
            self.pct.set_text(human_size(self.size))
        self.set_opacity(1.0 if active or frac >= 1 else 0.6)


class TransferRow(Gtk.Box):
    def __init__(self, job: TransferJob, subtitle: str | None = None,
                 prefix: Gtk.Widget | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.job = job
        self._subtitle = subtitle
        self._lines: list[_FileLine] = []
        self.add_css_class("nx-transfer")
        self.add_css_class("upload" if job.direction == Direction.UPLOAD else "download")

        top = Gtk.Box(spacing=14, vexpand=False)
        upload = job.direction == Direction.UPLOAD
        top.append(prefix or icon_bubble("go-up-symbolic" if upload else "go-down-symbolic",
                                         "red" if upload else ""))
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = label(job.title, ("heading",), ellipsize=True)
        titles.append(self.title)
        self.sub = label("", ("nx-dim", "caption"), ellipsize=True)
        titles.append(self.sub)
        top.append(titles)
        self.status = label("", ("nx-chip",))
        self.status.set_valign(Gtk.Align.CENTER)
        top.append(self.status)
        self.expander = Gtk.Image.new_from_icon_name("pan-down-symbolic")
        self.expander.add_css_class("nx-dim")
        self.expander.set_visible(False)
        top.append(self.expander)
        self.cancel_btn = button(icon="media-playback-stop-symbolic",
                                 css=("circular", "nx-stop"),
                                 tooltip="Остановить", on_click=lambda _b: job.cancel())
        self.cancel_btn.set_valign(Gtk.Align.CENTER)
        top.append(self.cancel_btn)
        self.append(top)

        # Клик по шапке раскрывает список файлов (когда их несколько).
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self._toggle())
        top.add_controller(click)
        self._top = top

        self.progress = Gtk.ProgressBar()
        self.append(self.progress)
        self.stats = label("", ("nx-dim", "caption"), ellipsize=True)
        self.append(self.stats)

        self.files_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.files_box.set_margin_top(4)
        self.revealer = Gtk.Revealer(child=self.files_box,
                                     transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.append(self.revealer)

        self._handler = job.connect("changed", lambda *_a: self.update())
        self.connect("destroy", lambda *_a: job.disconnect(self._handler))
        self.update()

    @property
    def expandable(self) -> bool:
        return 1 < len(self.job.files) <= MAX_FILE_LIST

    def _toggle(self) -> None:
        if not self.expandable:
            return
        opened = not self.revealer.get_reveal_child()
        self.revealer.set_reveal_child(opened)
        self.expander.set_from_icon_name("pan-up-symbolic" if opened else "pan-down-symbolic")
        self._update_files()

    def _update_files(self) -> None:
        j = self.job
        if not self._lines and self.expandable:
            for name, size in j.files:
                line = _FileLine(name, size)
                self._lines.append(line)
                self.files_box.append(line)
        for i, line in enumerate(self._lines):
            active = j.status == JobStatus.RUNNING and i == j.done_files
            line.update(j.file_fraction(i), active)

    def update(self) -> None:
        j = self.job
        dest = "на Switch" if j.direction == Direction.UPLOAD else "на ПК"
        self.sub.set_text(self._subtitle or f"{dest} · {j.dest_dir}")
        self.progress.set_fraction(j.fraction)
        expandable = self.expandable
        self.expander.set_visible(expandable)
        if expandable:
            self._top.set_cursor_from_name("pointer")
            self._top.set_tooltip_text("Показать файлы")
            if self.revealer.get_reveal_child():
                self._update_files()
        for c in ("success", "warning", "error", "accent"):
            self.status.remove_css_class(c)
        self.remove_css_class("done")
        self.remove_css_class("failed")
        self.status.set_text(STATUS_LABELS[JobStatus(j.status)])
        if j.status == JobStatus.DONE:
            self.status.add_css_class("success")
            self.add_css_class("done")
            took = max(j.finished_at - j.started_at, 0.001) if j.started_at else 0
            avg = j.total_bytes / took if took else 0
            self.stats.set_text(f"{plural(j.total_files, 'файл', 'файла', 'файлов')} · {human_size(j.total_bytes)}"
                                + (f" · в среднем {human_speed(avg)}" if avg else ""))
        elif j.status == JobStatus.FAILED:
            self.status.add_css_class("error")
            self.add_css_class("failed")
            self.stats.set_text(j.error or "Ошибка")
            self.stats.set_tooltip_text(j.error)
        elif j.status == JobStatus.CANCELLED:
            self.status.add_css_class("warning")
            self.stats.set_text(f"Передано {human_size(j.done_bytes)} из {human_size(j.total_bytes)}")
        elif j.status == JobStatus.RUNNING:
            self.status.add_css_class("accent")
            text = (f"{int(j.fraction * 100)}% · {human_size(j.done_bytes)} из "
                    f"{human_size(j.total_bytes)} · {human_speed(j.speed)} · "
                    f"осталось {human_eta(j.eta)}")
            if j.current_file.endswith("переподключение…"):
                text += " · переподключение…"
            elif j.total_files > 1 and not expandable:
                # Много файлов (бэкап): списка нет, показываем текущий.
                text += (f" · {min(j.done_files + 1, j.total_files)}/{j.total_files}: "
                         f"{j.current_file}")
            self.stats.set_text(text)
        elif j.status == JobStatus.PREPARING:
            self.status.add_css_class("accent")
            self.progress.pulse()
            self.stats.set_text("Составляем список файлов…")
        else:
            self.stats.set_text("Ожидает своей очереди")
        self.cancel_btn.set_visible(j.is_active)


class TransfersPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header = Gtk.Box(spacing=10)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        titles.append(label("Передачи", ("nx-page-title",)))
        self.subtitle = label("", ("nx-page-sub",))
        titles.append(self.subtitle)
        header.append(titles)
        self.cancel_all = button("Отменить все", "media-playback-stop-symbolic", ("nx-soft",),
                                 on_click=lambda _b: ctx.transfers.cancel_all())
        self.clear_btn = button("Очистить завершённые", "edit-clear-all-symbolic", ("nx-soft",),
                                on_click=lambda _b: self._clear())
        for b in (self.cancel_all, self.clear_btn):
            b.set_valign(Gtk.Align.CENTER)
            header.append(b)
        self.append(header)

        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.list.set_margin_bottom(24)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(self.list)
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.stack.add_named(sw, "list")
        self.empty = Adw.StatusPage(
            icon_name="network-transmit-receive-symbolic", title="Очередь пуста",
            description="Здесь появятся загрузки на Switch и скачивания на ПК. "
                        "Передачи идут в фоне — можно продолжать работу.")
        self.stack.add_named(self.empty, "empty")
        self.append(self.stack)

        self.rows: dict[int, TransferRow] = {}
        ctx.transfers.connect("job-added", lambda _m, job: self._add(job))
        ctx.transfers.connect("activity-changed", lambda *_a: self._sync())
        for job in ctx.transfers.jobs:
            self._add(job)
        self._sync()

    def _add(self, job: TransferJob) -> None:
        row = TransferRow(job)
        self.rows[job.id] = row
        self.list.prepend(row)
        self._sync()

    def _clear(self) -> None:
        self.ctx.transfers.clear_finished()
        keep = {j.id for j in self.ctx.transfers.jobs}
        for jid, row in list(self.rows.items()):
            if jid not in keep:
                self.list.remove(row)
                del self.rows[jid]
        self._sync()

    def _sync(self) -> None:
        jobs = self.ctx.transfers.jobs
        active = [j for j in jobs if j.is_active]
        done = [j for j in jobs if j.status == JobStatus.DONE]
        failed = [j for j in jobs if j.status == JobStatus.FAILED]
        # Только ненулевые счётчики; при пустой очереди подзаголовка нет — там своя заглушка.
        parts = [text for n, text in ((len(active), f"идёт: {len(active)}"),
                                      (len(done), f"завершено: {len(done)}"),
                                      (len(failed), f"с ошибкой: {len(failed)}")) if n]
        summary = " · ".join(parts)
        self.subtitle.set_text(summary[:1].upper() + summary[1:])
        self.subtitle.set_visible(bool(summary))
        self.cancel_all.set_sensitive(bool(active))
        self.clear_btn.set_sensitive(len(jobs) > len(active))
        self.stack.set_visible_child_name("list" if self.rows else "empty")
