"""Сценарии работы с модами: установка, резервное копирование, восстановление, удаление.

Соединяют логику (core.mods, очередь передач) с диалогами интерфейса.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Callable

from gi.repository import Adw, Gtk

from ..core.ftp_client import friendly_error
from ..core.mods import (CONTENTS_REL, DISABLED_REL, ModConflict, ModPackage, ModTitle,
                         PackageKind, analyze_package, backup_stamp, find_conflicts,
                         list_local_backups, package_files, set_mod_enabled)
from ..core.paths import plural, rjoin
from ..core.tasks import run_async
from ..core.transfers import JobStatus, Source, TransferJob
from .context import AppContext
from .game_picker import GamePicker
from .widgets import confirm


class ModActions:
    def __init__(self, ctx: AppContext, parent: Gtk.Widget, on_changed: Callable[[], None]):
        self.ctx = ctx
        self.parent = parent
        self.on_changed = on_changed
        self.existing_tids: set[str] = set()
        self.titles: dict[str, ModTitle] = {}

    # ---------------------------------------------------------------- пути
    @property
    def contents_path(self) -> str:
        return self.ctx.session.sd(CONTENTS_REL)

    @property
    def disabled_path(self) -> str:
        return self.ctx.session.sd(DISABLED_REL)

    def title_path(self, tid: str) -> str:
        return rjoin(self.contents_path, tid)

    def source_path(self, tid: str) -> str:
        """Где сейчас лежат файлы мода (у отключённого — в contents_disabled)."""
        t = self.titles.get(tid)
        return t.files_path if t is not None else self.title_path(tid)

    # ---------------------------------------------------------------- вкл / выкл
    def set_enabled(self, tid: str, enabled: bool,
                    on_done: Callable[[bool], None] | None = None) -> None:
        title = self.titles.get(tid)
        if title is None or not self.ctx.session.sd_ready:
            if on_done:
                on_done(False)
            return
        name = self.ctx.name_of(tid) or tid

        def done(_r: object) -> None:
            self.ctx.toast(f"Мод «{name}» {'включён' if enabled else 'отключён'}")
            self.ctx.session.notify_changed(self.contents_path)
            self.on_changed()
            if on_done:
                on_done(True)

        def fail(exc: BaseException) -> None:
            if isinstance(exc, ModConflict):
                self._alert("Не удалось " + ("включить" if enabled else "отключить") + " мод",
                            str(exc))
            else:
                self._error("Не удалось " + ("включить" if enabled else "отключить") + " мод",
                            exc)
            self.on_changed()
            if on_done:
                on_done(False)

        self.ctx.session.run(lambda c: set_mod_enabled(c, title, enabled), done, fail)

    def backup_root(self, tid: str) -> Path:
        return self.ctx.settings.backup_path / "Mods" / tid

    def backups(self, tid: str) -> list[Path]:
        return list_local_backups(self.backup_root(tid))

    # ---------------------------------------------------------------- установка
    def install(self, source: str, target_tid: str | None = None) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        self.ctx.toast("Анализ мода…", 1)
        run_async(lambda: analyze_package(source),
                  lambda pkg: self._on_analyzed(pkg, target_tid),
                  lambda exc: self._error("Не удалось открыть мод", exc))

    def _on_analyzed(self, pkg: ModPackage, target_tid: str | None) -> None:
        if pkg.kind == PackageKind.UNKNOWN:
            pkg.cleanup()
            self._alert("Неизвестная структура мода",
                        "Не найдены папки atmosphere/contents, <Title ID>, romfs или exefs. "
                        "Проверьте, что выбрана папка мода, а не архив внутри неё.")
            return
        if pkg.kind == PackageKind.TITLE:
            if target_tid:
                self._confirm_install(pkg, [target_tid], target_tid)
            else:
                self._pick_game(pkg)
            return
        tids = pkg.title_ids
        if target_tid and tids and target_tid not in tids:
            names = ", ".join(self.ctx.name_of(t) or t for t in tids)
            confirm(self.parent, "Мод для другой игры",
                    f"Этот мод предназначен для: {names}. Всё равно установить?",
                    "Установить", lambda: self._confirm_install(pkg, tids, None), destructive=False)
            return
        self._confirm_install(pkg, tids, None)

    def _pick_game(self, pkg: ModPackage) -> None:
        from ..core.titledb import TitleInfo
        preset = []
        for tid in sorted(self.existing_tids):
            info = self.ctx.titledb.get(tid)
            preset.append(info or TitleInfo(tid, tid))
        picker = GamePicker(self.ctx, lambda tid: self._confirm_install(pkg, [tid], tid),
                            "Для какой игры этот мод?",
                            "В моде нет Title ID. Выберите игру — файлы будут скопированы в "
                            "atmosphere/contents/<Title ID>.", preset)
        picker.connect("closed", lambda *_a: None)
        picker.present(self.parent)

    def _confirm_install(self, pkg: ModPackage, tids: list[str], title_tid: str | None) -> None:
        names = [self.ctx.name_of(t) or t for t in tids]
        replacing = [t for t in tids if t in self.existing_tids]
        body = pkg.description + ".\n\n" + "Игра: " + ", ".join(names)
        if not replacing:
            confirm(self.parent, "Установить мод?", body, "Установить",
                    lambda: self._do_install(pkg, title_tid, backup=[]), destructive=False)
            return
        # Для игры уже есть моды: проверяем, какие файлы совпадут.
        files = {t: f for t, f in package_files(pkg, title_tid).items() if t in replacing}
        contents = self.contents_path
        self.ctx.session.run(
            lambda c: find_conflicts(c, contents, files),
            lambda conflicts: self._confirm_replace(pkg, title_tid, body, replacing, conflicts),
            lambda exc: (pkg.cleanup(), self._error("Не удалось проверить установленные моды",
                                                    exc)))

    def _confirm_replace(self, pkg: ModPackage, title_tid: str | None, body: str,
                         replacing: list[str], conflicts: dict[str, list[str]]) -> None:
        disabled = [t for t in replacing if t in self.titles and self.titles[t].disabled_parts]
        if disabled:
            body += ("\n\nУ этой игры есть отключённый мод — он останется отключённым, "
                     "новые файлы будут включены.")
        if not conflicts:
            confirm(self.parent, "Добавить к установленным модам?",
                    body + "\n\nДля игры уже есть моды, но совпадающих файлов нет — "
                           "ничего не будет перезаписано.", "Установить",
                    lambda: self._do_install(pkg, title_tid, backup=[]), destructive=False)
            return
        total = sum(len(v) for v in conflicts.values())
        sample = [f for v in conflicts.values() for f in v][:6]
        listing = "\n".join(f"• {f}" for f in sample)
        if total > len(sample):
            listing += f"\n• …и ещё {total - len(sample)}"
        dialog = Adw.AlertDialog(
            heading="Конфликт файлов",
            body=body + f"\n\nНовый мод заменит {plural(total, 'файл', 'файла', 'файлов')} уже установленного мода:\n"
                        f"{listing}\n\nРекомендуем сделать резервную копию — тогда прежний мод "
                        "можно будет вернуть.")
        dialog.add_response("cancel", "Отмена")
        dialog.add_response("plain", "Без резервной копии")
        dialog.add_response("backup", "С резервной копией")
        dialog.set_response_appearance("backup", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("backup")
        dialog.set_close_response("cancel")
        backup = list(conflicts)

        def on_response(_d: Adw.AlertDialog, resp: str) -> None:
            if resp == "backup":
                self._do_install(pkg, title_tid, backup=backup)
            elif resp == "plain":
                self._do_install(pkg, title_tid, backup=[])
            else:
                pkg.cleanup()

        dialog.connect("response", on_response)
        dialog.present(self.parent)

    def _do_install(self, pkg: ModPackage, title_tid: str | None, backup: list[str]) -> None:
        def start_upload() -> None:
            items = [str(p) for p in pkg.upload_items]
            if pkg.kind == PackageKind.SD_ROOT:
                dest = self.ctx.session.sd_root
            elif pkg.kind == PackageKind.CONTENTS:
                dest = self.contents_path
            else:
                assert title_tid
                dest = self.title_path(title_tid)
            name = self.ctx.name_of(title_tid or (pkg.title_ids[0] if pkg.title_ids else "")) or "мод"
            self.ctx.transfers.upload(items, dest, title=f"Установка мода · {name}",
                                      on_finished=lambda job: self._install_finished(job, pkg))
            self.ctx.toast("Установка мода добавлена в очередь")

        if backup:
            pending = list(backup)

            def next_backup(_job: TransferJob | None = None) -> None:
                if _job is not None and _job.status != JobStatus.DONE:
                    pkg.cleanup()
                    self._alert("Резервная копия не создана",
                                f"Установка отменена, чтобы не потерять файлы.\n{_job.error}")
                    return
                if not pending:
                    start_upload()
                    return
                self.backup(pending.pop(0), on_finished=next_backup, quiet=True)

            next_backup()
        else:
            start_upload()

    def _install_finished(self, job: TransferJob, pkg: ModPackage) -> None:
        pkg.cleanup()
        if job.status == JobStatus.DONE:
            self.ctx.toast(f"Мод установлен · {plural(job.total_files, 'файл', 'файла', 'файлов')}")
        elif job.status == JobStatus.FAILED:
            self._alert("Ошибка установки мода", job.error)
        self.ctx.session.notify_changed(self.contents_path)
        self.on_changed()

    # ---------------------------------------------------------------- бэкап
    def backup(self, tid: str, on_finished: Callable[[TransferJob], None] | None = None,
               quiet: bool = False) -> TransferJob | None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return None
        stamp = backup_stamp()
        dest = self.backup_root(tid)
        name = self.ctx.name_of(tid) or tid

        def finished(job: TransferJob) -> None:
            if job.status == JobStatus.DONE and not quiet:
                self.ctx.toast(f"Резервная копия «{name}» сохранена")
            elif job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
                shutil.rmtree(dest / stamp, ignore_errors=True)
                if not quiet and job.status == JobStatus.FAILED:
                    self._alert("Не удалось создать резервную копию", job.error)
            self.on_changed()
            if on_finished:
                on_finished(job)

        job = self.ctx.transfers.download([Source(self.source_path(tid), True)], str(dest),
                                          title=f"Резервная копия мода · {name}", on_finished=finished,
                                          rename_to=stamp)
        if not quiet:
            self.ctx.toast("Резервное копирование добавлено в очередь")
        return job

    # ---------------------------------------------------------------- восстановление
    def restore(self, tid: str, backup_dir: Path) -> None:
        if not self.ctx.session.sd_ready:
            self.ctx.toast("Нет подключения к консоли")
            return
        check = Gtk.CheckButton(label="Удалить текущие файлы мода перед восстановлением", active=True)

        def do() -> None:
            clear = check.get_active()
            items = [str(p) for p in sorted(backup_dir.iterdir())]
            if not items:
                self.ctx.toast("Резервная копия пуста")
                return

            def upload(*_a: object) -> None:
                self.ctx.transfers.upload(
                    items, self.title_path(tid),
                    title=f"Восстановление мода · {self.ctx.name_of(tid) or tid}",
                    on_finished=self._restore_finished)
                self.ctx.toast("Восстановление добавлено в очередь")

            if clear and tid in self.existing_tids:
                self.ctx.session.run(lambda c: c.delete_recursive(self.title_path(tid)), upload,
                                     lambda exc: self._error("Не удалось очистить папку мода", exc))
            else:
                upload()

        confirm(self.parent, "Восстановить мод?",
                f"Файлы из копии от {backup_dir.name.replace('_', ' ')} будут загружены на консоль.",
                "Восстановить", do, destructive=False, extra=check)

    def _restore_finished(self, job: TransferJob) -> None:
        if job.status == JobStatus.DONE:
            self.ctx.toast("Мод восстановлен")
        elif job.status == JobStatus.FAILED:
            self._alert("Ошибка восстановления", job.error)
        self.on_changed()

    def delete_backup(self, path: Path) -> None:
        confirm(self.parent, "Удалить резервную копию?", f"Копия «{path.name}» будет удалена с ПК.",
                "Удалить", lambda: (shutil.rmtree(path, ignore_errors=True), self.on_changed()))

    # ---------------------------------------------------------------- удаление
    def delete(self, tid: str, on_deleted: Callable[[], None] | None = None) -> None:
        name = self.ctx.name_of(tid) or tid
        check = Gtk.CheckButton(label="Сначала сделать резервную копию на ПК", active=True)

        def do() -> None:
            paths = [p for p in (self.title_path(tid), rjoin(self.disabled_path, tid))]

            def delete_all(c) -> None:
                for p in paths:
                    try:
                        c.delete_recursive(p)
                    except Exception as exc:  # noqa: BLE001
                        if "550" not in str(exc):
                            raise

            def remove(*_a: object) -> None:
                self.ctx.session.run(
                    delete_all,
                    lambda _r: (self.ctx.toast(f"Моды «{name}» удалены"), self.on_changed(),
                                on_deleted and on_deleted()),
                    lambda exc: self._error("Не удалось удалить мод", exc))

            if check.get_active():
                def after_backup(job: TransferJob) -> None:
                    if job.status == JobStatus.DONE:
                        remove()
                    else:
                        self._alert("Удаление отменено", "Резервная копия не была создана.")
                self.backup(tid, on_finished=after_backup, quiet=True)
                self.ctx.toast("Создаём резервную копию перед удалением…")
            else:
                remove()

        confirm(self.parent, f"Удалить моды «{name}»?",
                f"Папка atmosphere/contents/{tid} будет полностью удалена с консоли.",
                "Удалить", do, extra=check)

    # ---------------------------------------------------------------- ошибки
    def _error(self, title: str, exc: BaseException) -> None:
        self._alert(title, friendly_error(exc))

    def _alert(self, title: str, body: str) -> None:
        d = Adw.AlertDialog(heading=title, body=body)
        d.add_response("ok", "Понятно")
        d.present(self.parent)
