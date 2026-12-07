"""Резервная копия SD-карты: выбор папок, инкрементальные копии, восстановление."""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from ..core import sd_backup
from ..core.ftp_client import friendly_error
from ..core.paths import human_size, plural
from ..core.tasks import run_async
from ..core.transfers import Direction, JobStatus, TransferJob
from .context import AppContext
from .transfers_page import TransferRow
from .widgets import (alert, button, card, confirm, label, offline_hint,
                      open_local_folder, page_head)


class BackupPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self.job: TransferJob | None = None
        self.checks: dict[str, Gtk.CheckButton] = {}
        self._loaded_for: str | None = None
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header, self.subtitle, actions = page_head(
            "Резервная копия SD",
            "Повторная копия скачивает только новые и изменённые файлы — остальное берётся "
            "из прошлой копии без лишнего места на диске")
        self.start_btn = button("Создать копию", "document-save-symbolic", ("nx-primary",),
                                on_click=lambda _b: self._start())
        actions.append(button(icon="folder-open-symbolic", css=("flat", "circular"),
                              tooltip="Открыть папку копий", on_click=lambda _b: self._open_dir()))
        actions.append(self.start_btn)
        self.append(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_bottom(24)

        # ---- что копировать
        sel, head = card("Что копировать", "Папки и файлы в корне SD-карты", "folder-symbolic",
                         spacing=0)  # отступ — внутри списка, чтобы свёрнутая карточка была ровной
        self.sel_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                   vhomogeneous=False, interpolate_size=True, margin_top=14)
        self.sel_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.sel_list.add_css_class("boxed-list")
        self.sel_stack.add_named(self.sel_list, "list")
        self.sel_stack.add_named(offline_hint(ctx), "offline")
        sp = Adw.Spinner()
        sp.set_size_request(32, 32)
        self.sel_stack.add_named(sp, "loading")
        # Список свёрнут: в подзаголовке — что выбрано, по клику раскрывается.
        self.sel_sub = head.get_last_child().get_last_child()
        self.sel_chevron = Gtk.Image.new_from_icon_name("pan-down-symbolic")
        self.sel_chevron.set_valign(Gtk.Align.CENTER)
        head.append(self.sel_chevron)
        head.set_cursor_from_name("pointer")
        head.set_tooltip_text("Показать список")
        click = Gtk.GestureClick()
        click.connect("released", lambda *_a: self._toggle_selection())
        head.add_controller(click)
        self.sel_revealer = Gtk.Revealer(child=self.sel_stack, reveal_child=False,
                                         transition_type=Gtk.RevealerTransitionType.SLIDE_DOWN)
        sel.append(self.sel_revealer)
        content.append(sel)

        # ---- текущая копия
        self.job_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        content.append(self.job_box)

        # ---- копии на ПК
        snaps, _head = card("Копии на ПК", "Каждую копию можно восстановить или удалить отдельно",
                            "drive-harddisk-symbolic", "green")
        self.snap_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.snap_list.add_css_class("boxed-list")
        snaps.append(self.snap_list)
        content.append(snaps)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(content)
        self.append(sw)

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._on_state()
        self.fill_snapshots()

    # ------------------------------------------------------------ состояние
    def on_shown(self) -> None:
        self._on_state()
        self.fill_snapshots()

    def _on_state(self) -> None:
        ready = self.ctx.session.sd_ready
        self.start_btn.set_sensitive(ready and not self._running())
        if not ready:
            self.sel_stack.set_visible_child_name("offline")
            self.sel_sub.set_text("Подключитесь к консоли, чтобы выбрать папки")
            self._loaded_for = None
            return
        key = f"{self.ctx.settings.host}|{self.ctx.session.sd_root}"
        if self._loaded_for != key:
            self._loaded_for = key
            self._load_root()

    def _running(self) -> bool:
        return self.job is not None and self.job.is_active

    def _load_root(self) -> None:
        self.sel_stack.set_visible_child_name("loading")
        root = self.ctx.session.sd_root

        def done(entries) -> None:
            self.sel_list.remove_all()
            self.checks.clear()
            chosen = set(self.ctx.settings.sd_backup_folders)
            for e in entries:
                heavy = sd_backup.HEAVY_DIRS.get(e.name.lower())
                sub = heavy or ("Папка" if e.is_dir else f"Файл · {human_size(e.size)}")
                row = Adw.ActionRow(title=e.name, subtitle=sub)
                row.set_title_lines(1)
                check = Gtk.CheckButton(active=(e.name in chosen) if chosen else not heavy)
                check.connect("toggled", lambda *_a: self._remember())
                row.add_prefix(check)
                row.set_activatable_widget(check)
                if heavy:
                    row.add_suffix(Gtk.Image.new_from_icon_name("dialog-warning-symbolic"))
                self.checks[e.name] = check
                self.sel_list.append(row)
            self.sel_stack.set_visible_child_name("list")
            self._sync_summary()

        def fail(exc: BaseException) -> None:
            self._loaded_for = None
            self.ctx.toast(f"Не удалось прочитать SD-карту: {friendly_error(exc)}")

        self.ctx.session.run(lambda c: c.list_dir(root), done, fail)

    def _remember(self) -> None:
        self.ctx.settings.sd_backup_folders = self._selected()
        self.ctx.settings.save()
        self._sync_summary()

    def _toggle_selection(self) -> None:
        opened = not self.sel_revealer.get_reveal_child()
        self.sel_revealer.set_reveal_child(opened)
        self.sel_chevron.set_from_icon_name("pan-up-symbolic" if opened else "pan-down-symbolic")
        self.sel_chevron.get_parent().set_tooltip_text("Скрыть список" if opened
                                                       else "Показать список")

    def _sync_summary(self) -> None:
        chosen = self._selected()
        if not self.checks:
            self.sel_sub.set_text("Папки и файлы в корне SD-карты")
        elif not chosen:
            self.sel_sub.set_text("Ничего не выбрано")
        else:
            names = ", ".join(chosen[:4]) + (f" и ещё {len(chosen) - 4}" if len(chosen) > 4 else "")
            self.sel_sub.set_text(f"Выбрано {len(chosen)} из {len(self.checks)}: {names}")

    def _selected(self) -> list[str]:
        return [n for n, c in self.checks.items() if c.get_active()]

    # ------------------------------------------------------------ создание копии
    def _start(self) -> None:
        if not self.ctx.session.sd_ready or self._running():
            return
        folders = self._selected()
        if not folders:
            self.ctx.toast("Отметьте хотя бы одну папку")
            return
        base = self.ctx.settings.backup_path
        plan, finish = sd_backup.make_planner(base, self.ctx.session.sd_root, folders)
        self.job = self.ctx.transfers.custom(Direction.DOWNLOAD, "Резервная копия SD",
                                             str(sd_backup.backups_root(base)), plan, finish,
                                             self._finished, skip_unreadable=True)
        self._show_job(self.job)
        self.start_btn.set_sensitive(False)

    def _show_job(self, job: TransferJob) -> None:
        while (c := self.job_box.get_first_child()) is not None:
            self.job_box.remove(c)
        self.job_box.append(TransferRow(job, subtitle="Копирование SD-карты на ПК"))
        self.job_box.set_visible(True)

    def _finished(self, job: TransferJob) -> None:
        self.start_btn.set_sensitive(self.ctx.session.sd_ready)
        if job.status == JobStatus.DONE:
            r = job.result
            self.ctx.toast(f"Копия готова: скачано {plural(r['downloaded'], 'файл', 'файла', 'файлов')}, "
                           f"{r['linked']} без изменений", 5)
            if job.skipped:
                names = "\n".join(p.rsplit("/", 1)[-1] for p in job.skipped)
                alert(self, "Некоторые файлы не скопированы",
                      f"Консоль не отдаёт эти файлы, они пропущены:\n\n{names}\n\n"
                      "Обычно это ключи и данные калибровки, которые Atmosphère "
                      "сохраняет в atmosphere/automatic_backups.")
        else:
            sd_backup.discard_incomplete(job)
            if job.status == JobStatus.FAILED:
                alert(self, "Копия не создана", job.error)
        self.fill_snapshots()

    # ------------------------------------------------------------ список копий
    def fill_snapshots(self) -> None:
        base = self.ctx.settings.backup_path
        self.snap_list.remove_all()
        snaps = sd_backup.list_snapshots(base)
        if not snaps:
            row = Adw.ActionRow(title="Копий пока нет",
                                subtitle="Отметьте папки и нажмите «Создать копию»")
            row.add_prefix(Gtk.Image.new_from_icon_name("document-save-symbolic"))
            self.snap_list.append(row)
            return
        for snap in snaps:
            st = snap.stats
            sub = f"{len(snap.files)} файлов · {human_size(snap.total_size)}"
            if st.get("linked"):
                sub += f" · новых данных {human_size(st.get('downloaded_bytes', 0))}"
            ver = snap.ultranx_version
            title = snap.title + (f" · Ultra NX {ver.replace('|', ' ')}" if ver else "")
            row = Adw.ActionRow(title=GLib.markup_escape_text(title), subtitle=sub)
            row.set_subtitle_lines(2)
            row.add_prefix(Gtk.Image.new_from_icon_name("drive-harddisk-symbolic"))
            folders = label(", ".join(snap.folders), ("nx-dim", "caption"), ellipsize=True)
            folders.set_max_width_chars(28)
            folders.set_valign(Gtk.Align.CENTER)
            row.add_suffix(folders)
            for icon, tip, cb in (
                    ("document-send-symbolic", "Восстановить на консоль", self._restore),
                    ("folder-open-symbolic", "Открыть", lambda s: open_local_folder(str(s.path))),
                    ("user-trash-symbolic", "Удалить копию", self._delete)):
                b = button(icon=icon, css=("flat",), tooltip=tip,
                           on_click=lambda _b, s=snap, cb=cb: cb(s))
                b.set_valign(Gtk.Align.CENTER)
                row.add_suffix(b)
            self.snap_list.append(row)

    def _delete(self, snap: sd_backup.Snapshot) -> None:
        def do() -> None:
            run_async(lambda: sd_backup.delete_snapshot(snap), lambda _r: self.fill_snapshots())

        confirm(self, "Удалить копию?",
                f"Копия от {snap.title} будет удалена с ПК. Остальные копии не пострадают.",
                "Удалить", do)

    def _restore(self, snap: sd_backup.Snapshot) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        items = sorted(p for p in snap.files_dir.iterdir()) if snap.files_dir.is_dir() else []
        if not items:
            self.ctx.toast("Копия пуста")
            return
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        checks = []
        for p in items:
            c = Gtk.CheckButton(label=p.name, active=True)
            checks.append((c, p))
            box.append(c)

        def do() -> None:
            chosen = [str(p) for c, p in checks if c.get_active()]
            if not chosen:
                return
            self.ctx.transfers.upload(chosen, self.ctx.session.sd_root,
                                      title=f"Восстановление SD · {snap.title}",
                                      on_finished=self._restored)
            self.ctx.toast("Восстановление добавлено в очередь")

        confirm(self, "Восстановить на SD-карту?",
                f"Файлы из копии от {snap.title} заменят такие же файлы на консоли. "
                "Файлы, которых нет в копии, останутся на SD. После восстановления папок "
                "atmosphere или bootloader перезагрузите консоль.",
                "Восстановить", do, destructive=False, extra=box)

    def _restored(self, job: TransferJob) -> None:
        if job.status == JobStatus.DONE:
            self.ctx.toast(f"Восстановлено файлов: {job.total_files}")
        elif job.status == JobStatus.FAILED:
            alert(self, "Ошибка восстановления", job.error)

    def _open_dir(self) -> None:
        p = sd_backup.backups_root(self.ctx.settings.backup_path)
        p.mkdir(parents=True, exist_ok=True)
        open_local_folder(str(p))
