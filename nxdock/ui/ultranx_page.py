"""Обновление сборки Ultra NX: проверка версии, безопасная установка и откат."""

from __future__ import annotations

import threading
from datetime import datetime

from gi.repository import Adw, Gio, GLib, Gtk

from ..core import ultranx
from ..core.ftp_client import Cancelled, friendly_error
from ..core.github import Release
from ..core.paths import human_size
from ..core.tasks import run_async
from ..core.transfers import Direction, JobStatus, TransferJob
from .context import AppContext
from .transfers_page import TransferRow
from .widgets import (alert, button, card, clamp, confirm, disconnected_status, format_date,
                      label, open_local_folder, page_head)

STEPS = [
    ("download", "Скачивание и проверка", "SHA-256 из релиза, целостность и структура архива"),
    ("backup", "Резервная копия", "Файлы SD, которые будут заменены, копируются на ПК"),
    ("install", "Установка", "Распаковка на SD-карту с заменой файлов"),
]
STATUS_TEXT = {"installed": ("Установлено", "success"), "failed": ("Прервано", "error"),
               "rolled-back": ("Откачено", "warning"), "backed-up": ("Не установлено", "")}


class StepRow(Gtk.Box):
    def __init__(self, title: str, subtitle: str):
        super().__init__(spacing=12)
        self.icon = Gtk.Image.new_from_icon_name("media-record-symbolic")
        self.icon.add_css_class("nx-step-idle")
        self.spinner = Adw.Spinner(visible=False)
        self.append(self.icon)
        self.append(self.spinner)
        t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        t.append(label(title, ("heading",)))
        self.sub = label(subtitle, ("nx-dim", "caption"), wrap=True)
        t.append(self.sub)
        self.append(t)

    def set_state(self, state: str, text: str | None = None) -> None:
        self.spinner.set_visible(state == "run")
        self.icon.set_visible(state != "run")
        for c in ("nx-step-idle", "nx-step-done", "nx-step-fail"):
            self.icon.remove_css_class(c)
        icon, css = {"idle": ("media-record-symbolic", "nx-step-idle"),
                     "done": ("object-select-symbolic", "nx-step-done"),
                     "fail": ("dialog-error-symbolic", "nx-step-fail"),
                     "run": ("media-record-symbolic", "")}[state]
        self.icon.set_from_icon_name(icon)
        if css:
            self.icon.add_css_class(css)
        if text is not None:
            self.sub.set_text(text)


def _pretty(version: str | None) -> str:
    """«3.1|R3» → «3.1 R3»."""
    return (version or "").replace("|", " ").strip()


class UltraNXPage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self.release: Release | None = None
        self.installed: str | None = None
        self._installed_checked = False
        self._busy = False
        self._cancel: threading.Event | None = None
        self._job: TransferJob | None = None
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header, self.subtitle, actions = page_head("Ultra NX")
        self.subtitle.set_visible(False)
        self.page_btn = button(icon="web-browser-symbolic", css=("flat", "circular"),
                               tooltip="Страница релиза на GitHub",
                               on_click=lambda _b: self._open_release())
        actions.append(self.page_btn)
        actions.append(button(icon="view-refresh-symbolic", css=("flat", "circular"),
                              tooltip="Проверить ещё раз", on_click=lambda _b: self.refresh(True)))
        self.append(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_bottom(24)

        # ---- версии
        hero = Gtk.Box(spacing=20)
        hero.add_css_class("nx-hero")
        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True,
                       valign=Gtk.Align.CENTER)
        self.hero_title = label("Проверяем версии…", ("nx-hero-title",), wrap=True)
        info.append(self.hero_title)
        # Две версии рядом: подпись мелко, номер крупно.
        versions = Gtk.Box(spacing=10, halign=Gtk.Align.START, margin_top=6)
        self.box_installed, self.cap_installed, self.val_installed = self._version_box()
        self.box_latest, self.cap_latest, self.val_latest = self._version_box()
        versions.append(self.box_installed)
        versions.append(self.box_latest)
        info.append(versions)
        self.hero_sub = label("", ("nx-hero-sub",), wrap=True)
        info.append(self.hero_sub)
        hero.append(info)
        self.update_btn = button("Обновить", css=("nx-primary", "pill"),
                                 on_click=lambda _b: self._ask_update())
        self.update_btn.set_valign(Gtk.Align.CENTER)
        hero.append(self.update_btn)
        content.append(hero)

        opts = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        opts.add_css_class("boxed-list")
        self.keep_row = Adw.SwitchRow(
            title="Сохранить мои настройки",
            subtitle="hekate_ipl.ini, system_settings.ini, настройки оверлеев и другие файлы "
                     "из preserve.txt сборки не будут заменены, если они уже есть на SD",
            active=ctx.settings.ultranx_keep_settings)
        self.keep_row.connect("notify::active", self._on_keep)
        opts.append(self.keep_row)
        content.append(opts)

        # ---- ход обновления
        self.progress_card, head = card("Ход обновления", "Не выключайте консоль и не закрывайте "
                                        "DBI до конца", "emblem-system-symbolic", "yellow")
        self.cancel_btn = button("Отменить", "media-playback-stop-symbolic", ("nx-soft",),
                                 on_click=lambda _b: self._cancel_update())
        self.cancel_btn.set_valign(Gtk.Align.CENTER)
        head.append(self.cancel_btn)
        self.steps: dict[str, StepRow] = {}
        for key, title, sub in STEPS:
            row = StepRow(title, sub)
            self.steps[key] = row
            self.progress_card.append(row)
        self.dl_bar = Gtk.ProgressBar(show_text=False)
        self.dl_bar.add_css_class("nx-mini-progress")
        self.progress_card.append(self.dl_bar)
        self.job_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.progress_card.append(self.job_box)
        self.progress_card.set_visible(False)
        content.append(self.progress_card)

        # ---- что нового
        notes, _h = card("Что нового", "", "dialog-information-symbolic")
        self.notes_label = label("", (), wrap=True, selectable=True)
        notes.append(self.notes_label)
        content.append(notes)

        # ---- история
        hist, head = card("Резервные копии обновлений",
                          "Откат возвращает заменённые файлы и удаляет добавленные обновлением",
                          "document-revert-symbolic", "green")
        open_btn = button(icon="folder-open-symbolic", css=("flat", "circular"),
                          tooltip="Открыть папку копий", on_click=lambda _b: self._open_backups())
        open_btn.set_valign(Gtk.Align.CENTER)
        head.append(open_btn)
        self.hist_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.hist_list.add_css_class("boxed-list")
        hist.append(self.hist_list)
        content.append(hist)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(clamp(content, 1000))
        self.stack.add_named(sw, "main")
        self.stack.add_named(disconnected_status(ctx), "offline")
        self.append(self.stack)

        ctx.session.connect("state-changed", lambda *_a: self._on_state())
        self._on_state()
        self.fill_history()

    # ------------------------------------------------------------ данные
    def on_shown(self) -> None:
        if self.release is None:
            self.refresh()
        elif not self._installed_checked:
            self._check_installed()
        self.fill_history()

    def _on_state(self) -> None:
        ready = self.ctx.session.sd_ready
        if not ready:
            self._installed_checked = False
        self.stack.set_visible_child_name("main" if ready or self._busy else "offline")
        if ready and self.get_mapped() and not self._installed_checked:
            self._check_installed()
        self._sync()

    def refresh(self, force: bool = False) -> None:
        self.hero_title.set_text("Проверяем версии…")
        run_async(lambda: ultranx.fetch_release(0 if force else 30 * 60), self._on_release,
                  lambda exc: (self.hero_sub.set_text(friendly_error(exc)), self.hero_sub.set_visible(True),
                               self.hero_title.set_text("Не удалось проверить обновления"),
                               self._sync()))
        self._check_installed()

    def _on_release(self, rel: Release) -> None:
        self.release = rel
        self.notes_label.set_text(ultranx.release_notes(rel) or "Описание релиза пустое.")
        self._sync()

    def _check_installed(self) -> None:
        if not self.ctx.session.sd_ready:
            return
        root = self.ctx.session.sd_root

        def done(ver: str | None) -> None:
            self.installed = ver
            self._installed_checked = True
            self._sync()

        self.ctx.session.run(lambda c: ultranx.installed_version(c, root), done,
                             lambda exc: self.ctx.toast(friendly_error(exc)))

    def _sync(self) -> None:
        rel = self.release
        latest = ultranx.release_version(rel) if rel else None
        asset = rel.asset(lambda n: n.lower() == ultranx.ASSET.lower()) if rel else None
        ready = self.ctx.session.sd_ready
        self.page_btn.set_sensitive(bool(rel and rel.html_url))
        content = self.update_btn.get_child()
        if rel is None:
            self.update_btn.set_visible(False)
            return
        same = ultranx.same_version(self.installed, latest)
        when = ""
        try:
            when = datetime.fromisoformat(rel.published.replace("Z", "+00:00")) \
                .astimezone().strftime("%d.%m.%Y")
        except ValueError:
            pass
        if not self._installed_checked:
            title = f"Ultra NX {_pretty(latest)}"
        elif same:
            title = "Установлена последняя версия"
        elif self.installed:
            title = "Доступно обновление"
        else:
            title = "Ultra NX не установлена"
        self.hero_title.set_text(title)
        self.box_installed.set_visible(self._installed_checked)
        self.cap_installed.set_text("НА КОНСОЛИ")
        self.val_installed.set_text(_pretty(self.installed) or "нет")
        self.cap_latest.set_text(f"ПОСЛЕДНЯЯ · {when}" if when else "ПОСЛЕДНЯЯ")
        self.val_latest.set_text(_pretty(latest))
        update = self._installed_checked and not same
        if update:
            self.box_latest.add_css_class("accent")
        else:
            self.box_latest.remove_css_class("accent")
        self.hero_sub.set_text("")
        self.hero_sub.set_visible(False)
        # Версия уже в заголовке — на кнопке не повторяем.
        content.set_label("Переустановить" if same else
                          ("Обновить" if self.installed else "Установить"))
        for c in ("nx-primary", "nx-soft"):
            self.update_btn.remove_css_class(c)
        self.update_btn.add_css_class("nx-soft" if same else "nx-primary")
        self.update_btn.set_visible(asset is not None)
        self.update_btn.set_sensitive(ready and not self._busy and self._installed_checked)

    @staticmethod
    def _version_box() -> tuple[Gtk.Box, Gtk.Label, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("nx-version-box")
        cap = label("", ("nx-version-cap",))
        val = label("", ("nx-version-val",))
        box.append(cap)
        box.append(val)
        return box, cap, val

    def _on_keep(self, *_a) -> None:
        self.ctx.settings.ultranx_keep_settings = self.keep_row.get_active()
        self.ctx.settings.save()

    # ------------------------------------------------------------ обновление
    def _ask_update(self) -> None:
        rel = self.release
        if rel is None or not self.ctx.session.sd_ready or self._busy:
            return
        latest = ultranx.release_version(rel)
        frm = _pretty(self.installed) or "не найдена"
        body = (f"Версия на консоли: {frm}. Будет установлена {_pretty(latest)}.\n\n"
                "Перед заменой файлы SD, которые изменит обновление, будут сохранены на ПК — "
                "обновление можно будет откатить.\n\n"
                "Не выключайте консоль и не закрывайте DBI до конца обновления. "
                "Убедитесь, что версия прошивки консоли поддерживается (см. «Что нового»).")
        if not self.installed:
            body += ("\n\nСборка Ultra NX на SD не найдена: если у вас другая сборка, её файлы "
                     "будут заменены файлами Ultra NX.")
        confirm(self, "Обновить Ultra NX?", body, "Обновить", self._run_update, destructive=False)

    def _run_update(self) -> None:
        rel = self.release
        assert rel is not None
        self._busy = True
        self._cancel = threading.Event()
        self.progress_card.set_visible(True)
        self.cancel_btn.set_visible(True)
        for key, _t, sub in STEPS:
            self.steps[key].set_state("idle", sub)
        self.steps["download"].set_state("run")
        self.dl_bar.set_visible(True)
        self.dl_bar.set_fraction(0)
        self._clear_job()
        self._sync()
        cancel = self._cancel

        def progress(text: str, frac: float) -> None:
            def ui() -> bool:
                self.steps["download"].set_state("run", text)
                self.dl_bar.set_fraction(frac)
                return False
            GLib.idle_add(ui)

        run_async(lambda: ultranx.prepare(rel, progress, cancel), self._prepared,
                  lambda exc: self._failed("download", exc))

    def _prepared(self, pkg: ultranx.Package) -> None:
        if self._cancel is not None and self._cancel.is_set():
            self._failed("download", Cancelled())
            return
        if not self.ctx.session.sd_ready:
            self._failed("download", RuntimeError("Нет подключения к консоли"))
            return
        self.dl_bar.set_visible(False)
        kept = len(pkg.preserve)
        self.steps["download"].set_state(
            "done", f"Архив проверен: {len(pkg.files)} файлов, {human_size(pkg.size)}")
        self.steps["backup"].set_state("run")
        keep = self.keep_row.get_active() and kept > 0
        plan, finish = ultranx.backup_planner(pkg, self.ctx.session.sd_root,
                                              self.ctx.settings.backup_path, keep, self.installed)
        job = self.ctx.transfers.custom(
            Direction.DOWNLOAD, f"Ultra NX {_pretty(pkg.version)} · резервная копия",
            str(ultranx.backups_root(self.ctx.settings.backup_path)), plan, finish,
            lambda j: self._backup_done(j, pkg))
        self._show_job(job)

    def _backup_done(self, job: TransferJob, pkg: ultranx.Package) -> None:
        if job.status != JobStatus.DONE:
            # SD ещё не тронута — откатывать нечего.
            ultranx.discard_backup(job.result.get("backup_dir"))
            self._failed("backup", Cancelled() if job.status == JobStatus.CANCELLED
                         else RuntimeError(job.error))
            return
        r = job.result
        note = f"Сохранено файлов: {len(r['replaced'])}"
        if r.get("kept"):
            note += f" · ваших настроек не тронем: {len(r['kept'])}"
        self.steps["backup"].set_state("done", note)
        self.steps["install"].set_state("run")
        plan, finish = ultranx.install_planner(pkg, self.ctx.session.sd_root, job)
        ijob = self.ctx.transfers.custom(
            Direction.UPLOAD, f"Ultra NX {_pretty(pkg.version)} · установка", self.ctx.session.sd_root,
            plan, finish, lambda j: self._install_done(j, pkg))
        self._show_job(ijob)

    def _install_done(self, job: TransferJob, pkg: ultranx.Package) -> None:
        self._busy = False
        self._cancel = None
        self.cancel_btn.set_visible(False)
        self.fill_history()
        if job.status == JobStatus.DONE:
            self.steps["install"].set_state("done", f"Записано файлов: {job.total_files}")
            self.installed = pkg.version
            self._sync()
            ultranx.clean_work_dir(pkg)
            d = Adw.AlertDialog(
                heading=f"Ultra NX {_pretty(pkg.version)} установлена",
                body="Перезагрузите консоль, чтобы загрузилась новая версия Atmosphère: "
                     "удерживайте кнопку питания → «Параметры питания» → «Перезапуск».")
            d.add_response("ok", "Готово")
            d.present(self)
            return
        self.steps["install"].set_state("fail", job.error or "Установка отменена")
        self._sync()
        backups = ultranx.list_backups(self.ctx.settings.backup_path)
        backup = next((b for b in backups if str(b.path) == job.result.get("backup_dir")), None)
        d = Adw.AlertDialog(
            heading="Обновление прервано",
            body=("Часть файлов на SD уже заменена. Рекомендуем откатить изменения — "
                  "консоль вернётся к прежней версии." +
                  (f"\n\nПричина: {job.error}" if job.error else "")))
        d.add_response("later", "Позже")
        if backup is not None:
            d.add_response("rollback", "Откатить")
            d.set_response_appearance("rollback", Adw.ResponseAppearance.SUGGESTED)
            d.set_default_response("rollback")
        d.connect("response", lambda _d, r: r == "rollback" and self._rollback(backup, ask=False))
        d.present(self)

    def _failed(self, step: str, exc: BaseException) -> None:
        self._busy = False
        self._cancel = None
        self.cancel_btn.set_visible(False)
        self.dl_bar.set_visible(False)
        cancelled = isinstance(exc, Cancelled)
        msg = "Отменено" if cancelled else friendly_error(exc)
        self.steps[step].set_state("fail", msg)
        self._sync()
        self.fill_history()
        if not cancelled:
            alert(self, "Обновление не выполнено", f"{msg}\n\nФайлы на консоли не изменены.")

    def _cancel_update(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        if self._job is not None and self._job.is_active:
            self._job.cancel()

    def _show_job(self, job: TransferJob) -> None:
        self._job = job
        self._clear_job()
        self.job_box.append(TransferRow(job))

    def _clear_job(self) -> None:
        while (c := self.job_box.get_first_child()) is not None:
            self.job_box.remove(c)

    # ------------------------------------------------------------ история и откат
    def fill_history(self) -> None:
        self.hist_list.remove_all()
        backups = ultranx.list_backups(self.ctx.settings.backup_path)
        if not backups:
            row = Adw.ActionRow(title="Обновлений через NX Dock ещё не было",
                                subtitle="Копия создаётся автоматически перед каждым обновлением")
            row.add_prefix(Gtk.Image.new_from_icon_name("document-revert-symbolic"))
            self.hist_list.append(row)
            return
        for b in backups:
            d = b.data
            title = f"{_pretty(d.get('from_version')) or 'другая сборка'} → {_pretty(d.get('to_version'))}"
            sub = (f"{format_date(b.created)} · заменено {len(d.get('replaced', []))}, "
                   f"добавлено {len(d.get('added_files', []))}")
            row = Adw.ActionRow(title=GLib.markup_escape_text(title), subtitle=sub)
            text, css = STATUS_TEXT.get(b.status, (b.status, ""))
            chip = label(text, ("nx-chip",) + ((css,) if css else ()))
            chip.set_valign(Gtk.Align.CENTER)
            row.add_suffix(chip)
            if b.status in ("installed", "failed"):
                rb = button("Откатить", "document-revert-symbolic", ("nx-soft",),
                            on_click=lambda _b, b=b: self._rollback(b))
                rb.set_valign(Gtk.Align.CENTER)
                row.add_suffix(rb)
            delete = button(icon="user-trash-symbolic", css=("flat",), tooltip="Удалить копию",
                            on_click=lambda _b, b=b: self._delete_backup(b))
            delete.set_valign(Gtk.Align.CENTER)
            row.add_suffix(delete)
            self.hist_list.append(row)

    def _rollback(self, backup: ultranx.UpdateBackup | None, ask: bool = True) -> None:
        if backup is None:
            return
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        d = backup.data

        def do() -> None:
            self._busy = True
            self._sync()
            plan, finish = ultranx.rollback_planner(backup, self.ctx.session.sd_root)
            job = self.ctx.transfers.custom(
                Direction.UPLOAD, f"Откат Ultra NX к {_pretty(d.get('from_version')) or 'прежней сборке'}",
                self.ctx.session.sd_root, plan, finish, self._rollback_done)
            self.progress_card.set_visible(True)
            for key, _t, sub in STEPS:
                self.steps[key].set_visible(False)
            self.dl_bar.set_visible(False)
            self.cancel_btn.set_visible(False)  # откат лучше не прерывать
            self._show_job(job)

        if not ask:
            do()
            return
        confirm(self, "Откатить обновление?",
                f"Вернутся {len(d.get('replaced', []))} заменённых файлов, а "
                f"{len(d.get('added_files', []))} добавленных обновлением будут удалены. "
                "После отката перезагрузите консоль.", "Откатить", do)

    def _rollback_done(self, job: TransferJob) -> None:
        self._busy = False
        for row in self.steps.values():
            row.set_visible(True)
        self.fill_history()
        self._installed_checked = False
        self._check_installed()
        if job.status == JobStatus.DONE:
            alert(self, "Откат выполнен", "Прежние файлы возвращены. Перезагрузите консоль.")
        elif job.status == JobStatus.FAILED:
            alert(self, "Откат не завершён", f"{job.error}\n\nМожно запустить откат ещё раз.")
        self._sync()

    def _delete_backup(self, backup: ultranx.UpdateBackup) -> None:
        confirm(self, "Удалить резервную копию?",
                "Без неё откатить это обновление будет нельзя.", "Удалить",
                lambda: (ultranx.delete_backup(backup), self.fill_history()))

    def _open_backups(self) -> None:
        p = ultranx.backups_root(self.ctx.settings.backup_path)
        p.mkdir(parents=True, exist_ok=True)
        open_local_folder(str(p))

    def _open_release(self) -> None:
        if self.release is not None and self.release.html_url:
            Gio.AppInfo.launch_default_for_uri(self.release.html_url, None)
