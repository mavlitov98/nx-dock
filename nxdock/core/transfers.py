"""Очередь передач файлов: загрузка на консоль и скачивание на ПК.

Передачи выполняются в отдельном потоке на собственном FTP-соединении,
поэтому просмотр файлов во время копирования не блокируется.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Callable

from gi.repository import GLib, GObject

from .ftp_client import Cancelled, ConnectionLost, FtpClient, friendly_error, NETWORK_ERRORS
from .paths import plural, rjoin, rparent

log = logging.getLogger(__name__)

MAX_FILE_ATTEMPTS = 4
UI_UPDATE_INTERVAL = 0.15


class Direction(IntEnum):
    UPLOAD = 0
    DOWNLOAD = 1


class JobStatus(IntEnum):
    QUEUED = 0
    PREPARING = 1
    RUNNING = 2
    DONE = 3
    FAILED = 4
    CANCELLED = 5


STATUS_LABELS = {
    JobStatus.QUEUED: "В очереди",
    JobStatus.PREPARING: "Подготовка…",
    JobStatus.RUNNING: "Передача",
    JobStatus.DONE: "Готово",
    JobStatus.FAILED: "Ошибка",
    JobStatus.CANCELLED: "Отменено",
}


@dataclass
class Source:
    """Что передаём: локальный путь (upload) или удалённый (download)."""
    path: str
    is_dir: bool
    size: int = 0


class TransferJob(GObject.Object):
    __gsignals__ = {
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    _counter = 0

    def __init__(self, direction: Direction, sources: list[Source], dest_dir: str, title: str,
                 on_finished: Callable[["TransferJob"], None] | None = None,
                 rename_to: str | None = None,
                 planner: "Planner | None" = None,
                 finisher: "Finisher | None" = None):
        super().__init__()
        TransferJob._counter += 1
        self.id = TransferJob._counter
        self.direction = direction
        self.sources = sources
        self.dest_dir = dest_dir
        self.rename_to = rename_to  # имя для единственного источника в месте назначения
        self.title = title
        self.on_finished = on_finished
        self.status = JobStatus.QUEUED
        self.total_bytes = 0
        self.done_bytes = 0
        self.total_files = 0
        self.done_files = 0
        self.current_file = ""
        self.files: list[tuple[str, int]] = []  # (имя, размер) по порядку передачи
        self.speed = 0.0
        self.error = ""
        self.started_at = 0.0
        self.finished_at = 0.0
        self.cancel_event = threading.Event()
        # Своя логика задачи (бэкап SD, обновление пакета): план операций и шаг после них.
        self.planner = planner
        self.finisher = finisher
        self.result: dict = {}
        # Скачивание: файлы, которые консоль не отдаёт (550), пропускаются, а не валят задачу.
        self.skip_unreadable = False
        self.skipped: list[str] = []
        self._speed_samples: list[tuple[float, int]] = []

    # ---- вычисляемые значения
    @property
    def fraction(self) -> float:
        if self.status == JobStatus.DONE:
            return 1.0
        if self.total_bytes <= 0:
            return 0.0 if self.total_files == 0 else self.done_files / max(self.total_files, 1)
        return min(1.0, self.done_bytes / self.total_bytes)

    @property
    def eta(self) -> float | None:
        if self.speed <= 1:
            return None
        return (self.total_bytes - self.done_bytes) / self.speed

    @property
    def is_active(self) -> bool:
        return self.status in (JobStatus.QUEUED, JobStatus.PREPARING, JobStatus.RUNNING)

    def file_fraction(self, i: int) -> float:
        """Доля переданного для i-го файла из self.files."""
        if self.status == JobStatus.DONE or i < self.done_files:
            return 1.0
        if i > self.done_files or self.status != JobStatus.RUNNING:
            return 0.0
        size = self.files[i][1]
        before = sum(sz for _n, sz in self.files[:i])
        return 1.0 if size <= 0 else max(0.0, min(1.0, (self.done_bytes - before) / size))

    def cancel(self) -> None:
        self.cancel_event.set()

    def report(self, text: str) -> None:
        """Показать текущий шаг (вызывается из рабочего потока)."""
        self.current_file = text
        GLib.idle_add(lambda: (self.emit("changed"), False)[1])

    def check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()

    def _sample_speed(self) -> None:
        now = time.monotonic()
        self._speed_samples.append((now, self.done_bytes))
        # Скорость считаем по скользящему окну в 3 секунды.
        while self._speed_samples and now - self._speed_samples[0][0] > 3:
            self._speed_samples.pop(0)
        if len(self._speed_samples) >= 2:
            t0, b0 = self._speed_samples[0]
            dt = now - t0
            if dt > 0.2:
                self.speed = max(0.0, (self.done_bytes - b0) / dt)


@dataclass
class FileOp:
    src: str
    dst: str
    size: int


_FileOp = FileOp
Planner = Callable[[FtpClient, TransferJob], tuple[list[str], list[FileOp]]]
Finisher = Callable[[FtpClient, TransferJob], None]


class TransferManager(GObject.Object):
    __gsignals__ = {
        "job-added": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "job-finished": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "activity-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, client_factory: Callable[[], FtpClient],
                 on_connection_lost: Callable[[str], None] | None = None):
        super().__init__()
        self._client_factory = client_factory
        self._client: FtpClient | None = None
        self._queue: "queue.Queue[TransferJob]" = queue.Queue()
        self._on_connection_lost = on_connection_lost
        self.jobs: list[TransferJob] = []
        self._thread = threading.Thread(target=self._worker, daemon=True, name="transfers")
        self._thread.start()

    # ------------------------------------------------------------ API (главный поток)
    def upload(self, local_paths: list[str], remote_dir: str, title: str | None = None,
               on_finished: Callable[[TransferJob], None] | None = None,
               rename_to: str | None = None) -> TransferJob:
        sources = [Source(p, os.path.isdir(p)) for p in local_paths]
        title = title or self._make_title("Загрузка на Switch", local_paths)
        return self._add(TransferJob(Direction.UPLOAD, sources, remote_dir, title, on_finished,
                                     rename_to))

    def download(self, remote: list[Source], local_dir: str, title: str | None = None,
                 on_finished: Callable[[TransferJob], None] | None = None,
                 rename_to: str | None = None) -> TransferJob:
        title = title or self._make_title("Скачивание на ПК", [s.path for s in remote])
        return self._add(TransferJob(Direction.DOWNLOAD, remote, local_dir, title, on_finished,
                                     rename_to))

    def custom(self, direction: Direction, title: str, dest_dir: str, planner: Planner,
               finisher: Finisher | None = None,
               on_finished: Callable[[TransferJob], None] | None = None,
               skip_unreadable: bool = False) -> TransferJob:
        """Задача со своим планом: planner(client, job) → (папки, операции) в рабочем потоке."""
        job = TransferJob(Direction(direction), [], dest_dir, title, on_finished,
                          planner=planner, finisher=finisher)
        job.skip_unreadable = skip_unreadable
        return self._add(job)

    def active_jobs(self) -> list[TransferJob]:
        return [j for j in self.jobs if j.is_active]

    def clear_finished(self) -> None:
        self.jobs = [j for j in self.jobs if j.is_active]

    def cancel_all(self) -> None:
        for j in self.jobs:
            if j.is_active:
                j.cancel()

    def invalidate_connection(self) -> None:
        """Сбросить соединение передач (например, после смены адреса)."""
        client = self._client
        if client is not None:
            client.reset()
        self._client = None

    @staticmethod
    def _make_title(prefix: str, paths: list[str]) -> str:
        if len(paths) == 1:
            return os.path.basename(paths[0].rstrip("/")) or paths[0]
        return f"{prefix}: {plural(len(paths), 'объект', 'объекта', 'объектов')}"

    def _add(self, job: TransferJob) -> TransferJob:
        self.jobs.append(job)
        self._queue.put(job)
        self.emit("job-added", job)
        self.emit("activity-changed")
        return job

    # ------------------------------------------------------------ рабочий поток
    def _emit_changed(self, job: TransferJob) -> None:
        GLib.idle_add(lambda: (job.emit("changed"), False)[1])

    def _worker(self) -> None:
        while True:
            job = self._queue.get()
            if job.cancel_event.is_set():
                job.status = JobStatus.CANCELLED
                self._finish(job)
                continue
            try:
                self._run_job(job)
                job.status = JobStatus.DONE
            except Cancelled:
                job.status = JobStatus.CANCELLED
                if self._client is not None:
                    self._client.reset()
            except Exception as exc:  # noqa: BLE001
                log.exception("Передача «%s» завершилась ошибкой", job.title)
                job.status = JobStatus.FAILED
                job.error = friendly_error(exc)
                if self._client is not None:
                    self._client.reset()
                if isinstance(exc, ConnectionLost) and self._on_connection_lost:
                    cb = self._on_connection_lost
                    GLib.idle_add(lambda: (cb(job.error), False)[1])
            self._finish(job)

    def _finish(self, job: TransferJob) -> None:
        job.finished_at = time.time()
        job.speed = 0

        def notify() -> bool:
            job.emit("changed")
            self.emit("job-finished", job)
            self.emit("activity-changed")
            if job.on_finished:
                try:
                    job.on_finished(job)
                except Exception:  # noqa: BLE001
                    log.exception("Ошибка в on_finished")
            return False

        GLib.idle_add(notify)

    def _get_client(self) -> FtpClient:
        if self._client is None:
            self._client = self._client_factory()
        return self._client

    def _run_job(self, job: TransferJob) -> None:
        job.status = JobStatus.PREPARING
        job.started_at = time.time()
        self._emit_changed(job)
        client = self._get_client()

        if job.planner is not None:
            dirs, ops = job.planner(client, job)
        elif job.direction == Direction.UPLOAD:
            dirs, ops = self._plan_upload(job)
        else:
            dirs, ops = self._plan_download(job, client)

        job.files = [(os.path.basename(op.src), op.size) for op in ops]
        job.total_files = len(ops)
        job.total_bytes = sum(op.size for op in ops)
        job.status = JobStatus.RUNNING
        self._emit_changed(job)

        # Создаём структуру папок.
        if job.direction == Direction.UPLOAD:
            known: set[str] = set(job.result.get("existing_dirs", ()))
            if dirs:
                job.report("Создание папок…")
            self._with_retry(job, lambda: client.makedirs(job.dest_dir, known))
            for d in dirs:
                if job.cancel_event.is_set():
                    raise Cancelled()
                self._with_retry(job, lambda d=d: client.makedirs(d, known))
        else:
            os.makedirs(job.dest_dir, exist_ok=True)
            for d in dirs:
                os.makedirs(d, exist_ok=True)

        last_ui = 0.0
        for op in ops:
            if job.cancel_event.is_set():
                raise Cancelled()
            job.current_file = os.path.basename(op.src)
            base_done = job.done_bytes

            def progress(n: int) -> None:
                nonlocal last_ui
                job.done_bytes += n
                now = time.monotonic()
                if now - last_ui >= UI_UPDATE_INTERVAL:
                    last_ui = now
                    job._sample_speed()  # noqa: SLF001
                    self._emit_changed(job)

            attempt = 0
            while True:
                attempt += 1
                try:
                    if job.direction == Direction.UPLOAD:
                        client.upload_file(op.src, op.dst, progress, job.cancel_event)
                    else:
                        client.download_file(op.src, op.dst, progress, job.cancel_event,
                                             resume=attempt > 1)
                    break
                except Cancelled:
                    self._cleanup_partial(job, op, client)
                    raise
                except (ConnectionLost, *NETWORK_ERRORS) as exc:
                    if attempt >= MAX_FILE_ATTEMPTS:
                        raise ConnectionLost(friendly_error(exc)) from exc
                    log.warning("Обрыв при передаче %s (попытка %d): %s", op.src, attempt, exc)
                    if job.direction == Direction.UPLOAD:
                        job.done_bytes = base_done  # загрузка начнётся сначала
                    else:
                        job.done_bytes = base_done + (os.path.getsize(op.dst)
                                                      if os.path.exists(op.dst) else 0)
                    job.current_file = f"{os.path.basename(op.src)} — переподключение…"
                    self._emit_changed(job)
                    self._reconnect(job, client)
                except Exception as exc:  # noqa: BLE001
                    # Например, ключи в atmosphere/automatic_backups: Atmosphère их не отдаёт.
                    if not (job.skip_unreadable and job.direction == Direction.DOWNLOAD
                            and str(exc).startswith("550")):
                        raise
                    log.warning("Пропущен недоступный файл %s: %s", op.src, exc)
                    self._cleanup_partial(job, op, client)
                    job.skipped.append(op.src)
                    break
            job.done_files += 1
            job.done_bytes = base_done + op.size
            self._emit_changed(job)

        if job.finisher is not None:
            job.check_cancel()
            job.report("Завершение…")
            self._with_retry(job, lambda: job.finisher(client, job))

    def _with_retry(self, job: TransferJob, fn: Callable[[], object]) -> object:
        for attempt in range(1, MAX_FILE_ATTEMPTS + 1):
            try:
                return fn()
            except (ConnectionLost, *NETWORK_ERRORS):
                if attempt >= MAX_FILE_ATTEMPTS:
                    raise
                self._reconnect(job, self._get_client())
        return None

    def _reconnect(self, job: TransferJob, client: FtpClient) -> None:
        delay = 1.0
        for _ in range(6):
            if job.cancel_event.wait(delay):
                raise Cancelled()
            try:
                client.connect()
                return
            except Exception as exc:  # noqa: BLE001
                log.info("Переподключение для передачи не удалось: %s", exc)
                delay = min(delay * 2, 10)
        raise ConnectionLost("Не удалось восстановить соединение с консолью")

    def _cleanup_partial(self, job: TransferJob, op: _FileOp, client: FtpClient) -> None:
        try:
            if job.direction == Direction.DOWNLOAD:
                if os.path.exists(op.dst):
                    os.remove(op.dst)
            else:
                client.reset()
                client.delete_file(op.dst)
        except Exception:  # noqa: BLE001
            pass

    # ---- планирование
    def _target_name(self, job: TransferJob, name: str) -> str:
        if job.rename_to and len(job.sources) == 1:
            return job.rename_to
        return name

    def _plan_upload(self, job: TransferJob) -> tuple[list[str], list[_FileOp]]:
        dirs: list[str] = []
        ops: list[_FileOp] = []
        for src in job.sources:
            path = src.path.rstrip("/") or src.path
            name = self._target_name(job, os.path.basename(path))
            if os.path.isdir(path):
                root_remote = rjoin(job.dest_dir, name)
                dirs.append(root_remote)
                for cur, subdirs, files in os.walk(path):
                    subdirs.sort()
                    rel = os.path.relpath(cur, path)
                    remote_cur = root_remote if rel == "." else rjoin(root_remote, rel.replace(os.sep, "/"))
                    if rel != ".":
                        dirs.append(remote_cur)
                    for f in sorted(files):
                        lp = os.path.join(cur, f)
                        if os.path.islink(lp) and not os.path.exists(lp):
                            continue
                        ops.append(_FileOp(lp, rjoin(remote_cur, f), os.path.getsize(lp)))
                    if job.cancel_event.is_set():
                        raise Cancelled()
            elif os.path.isfile(path):
                ops.append(_FileOp(path, rjoin(job.dest_dir, name), os.path.getsize(path)))
            else:
                raise FileNotFoundError(f"Файл не найден: {path}")
        return dirs, ops

    def _plan_download(self, job: TransferJob, client: FtpClient) -> tuple[list[str], list[_FileOp]]:
        dirs: list[str] = []
        ops: list[_FileOp] = []
        for src in job.sources:
            name = self._target_name(job, src.path.rstrip("/").rsplit("/", 1)[-1])
            if src.is_dir:
                local_root = os.path.join(job.dest_dir, name)
                dirs.append(local_root)
                prefix = src.path.rstrip("/") + "/"
                entries = self._with_retry(job, lambda s=src: list(client.walk_files(s.path)))
                for e in entries or []:
                    if job.cancel_event.is_set():
                        raise Cancelled()
                    rel = e.path[len(prefix):] if e.path.startswith(prefix) else e.name
                    local = os.path.join(local_root, *rel.split("/"))
                    if e.is_dir:
                        dirs.append(local)
                    else:
                        ops.append(_FileOp(e.path, local, e.size))
            else:
                size = src.size
                if not size:
                    try:
                        parent = rparent(src.path)
                        for e in client.list_dir(parent):
                            if e.path == src.path:
                                size = e.size
                                break
                    except Exception:  # noqa: BLE001
                        size = 0
                ops.append(_FileOp(src.path, os.path.join(job.dest_dir, name), size))
        return dirs, ops
