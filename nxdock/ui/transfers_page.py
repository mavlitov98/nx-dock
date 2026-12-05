"""Очередь передач: прогресс, скорость, отмена."""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from ..core.paths import human_eta, human_size, human_speed
from ..core.transfers import Direction, JobStatus, STATUS_LABELS, TransferJob
from .context import AppContext
from .widgets import button, clamp, icon_bubble, label


class TransferRow(Gtk.Box):
    def __init__(self, job: TransferJob, subtitle: str | None = None,
                 prefix: Gtk.Widget | None = None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.job = job
        self._subtitle = subtitle
        self.add_css_class("sm-transfer")
        self.add_css_class("upload" if job.direction == Direction.UPLOAD else "download")

        top = Gtk.Box(spacing=14, vexpand=False)
        upload = job.direction == Direction.UPLOAD
        top.append(prefix or icon_bubble("go-up-symbolic" if upload else "go-down-symbolic",
                                         "red" if upload else ""))
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True, valign=Gtk.Align.CENTER)
        self.title = label(job.title, ("heading",), ellipsize=True)
        titles.append(self.title)
        self.sub = label("", ("sm-dim", "caption"), ellipsize=True)
        titles.append(self.sub)
        top.append(titles)
        self.status = label("", ("sm-chip",))
        self.status.set_valign(Gtk.Align.CENTER)
        top.append(self.status)
        self.cancel_btn = button(icon="process-stop-symbolic", css=("flat", "circular"),
                                 tooltip="Отменить", on_click=lambda _b: job.cancel())
        self.cancel_btn.set_valign(Gtk.Align.CENTER)
        top.append(self.cancel_btn)
        self.append(top)

        self.progress = Gtk.ProgressBar()
        self.append(self.progress)
        self.stats = label("", ("sm-dim", "caption"), ellipsize=True)
        self.append(self.stats)
        self._handler = job.connect("changed", lambda *_a: self.update())
        self.connect("destroy", lambda *_a: job.disconnect(self._handler))
        self.update()

    def update(self) -> None:
        j = self.job
        dest = "на Switch" if j.direction == Direction.UPLOAD else "на ПК"
        self.sub.set_text(self._subtitle or f"{dest} · {j.dest_dir}")
        self.progress.set_fraction(j.fraction)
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
            self.stats.set_text(f"{j.total_files} файл(ов) · {human_size(j.total_bytes)}"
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
            pct = int(j.fraction * 100)
            text = (f"{pct}% · {human_size(j.done_bytes)} из {human_size(j.total_bytes)} · "
                    f"{human_speed(j.speed)} · осталось {human_eta(j.eta)}")
            # Имя файла показываем, только когда файлов несколько: у одиночного оно уже в
            # заголовке или подзаголовке.
            if j.total_files > 1:
                text += (f" · файл {min(j.done_files + 1, j.total_files)}/{j.total_files}: "
                         f"{j.current_file}")
            elif j.current_file.endswith("переподключение…"):
                text += " · переподключение…"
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
        titles.append(label("Передачи", ("sm-page-title",)))
        self.subtitle = label("", ("sm-page-sub",))
        titles.append(self.subtitle)
        header.append(titles)
        self.cancel_all = button("Отменить все", "process-stop-symbolic", ("sm-soft",),
                                 on_click=lambda _b: ctx.transfers.cancel_all())
        self.clear_btn = button("Очистить завершённые", "edit-clear-all-symbolic", ("sm-soft",),
                                on_click=lambda _b: self._clear())
        for b in (self.cancel_all, self.clear_btn):
            b.set_valign(Gtk.Align.CENTER)
            header.append(b)
        self.append(header)

        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.list.set_margin_bottom(24)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(clamp(self.list, 1000))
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
        parts = [f"Активных: {len(active)}", f"завершено: {len(done)}"]
        if failed:
            parts.append(f"с ошибкой: {len(failed)}")
        self.subtitle.set_text(" · ".join(parts))
        self.cancel_all.set_sensitive(bool(active))
        self.clear_btn.set_sensitive(len(jobs) > len(active))
        self.stack.set_visible_child_name("list" if self.rows else "empty")
