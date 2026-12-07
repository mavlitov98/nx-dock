"""Локальная база соответствий Title ID → название игры.

База хранится в ~/.local/share/nxdock/titledb.json.gz. В репозиторий она не входит:
при первом запуске скачивается из blawar/titledb (см. TitleDB.needs_download).
Источник обновления — JSON в формате blawar/titledb (по умолчанию US.en.json),
также поддерживается простой словарь {"0100...": "Название"}.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import re
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .paths import DATA_DIR, USER_DATA_DIR

log = logging.getLogger(__name__)

# Старые версии клали базу в пакет; если такой файл остался — используем его.
BUNDLED_DB = DATA_DIR / "titledb.json.gz"
USER_DB = USER_DATA_DIR / "titledb.json.gz"

TITLE_ID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")
USER_AGENT = "NXDock/1.1 (+titledb updater)"


@dataclass
class TitleInfo:
    title_id: str
    name: str
    icon_url: str = ""
    publisher: str = ""


def _name_key(name: str) -> str:
    """Название для сравнения: только буквы и цифры в нижнем регистре."""
    return "".join(ch for ch in name.lower() if ch.isalnum())


def is_title_id(text: str) -> bool:
    return bool(TITLE_ID_RE.match(text or ""))


def base_title_id(tid: str) -> str:
    """Title ID обновления (…800) и DLC (…1xxx и выше) → Title ID базовой игры."""
    tid = tid.upper()
    if not is_title_id(tid):
        return tid
    value = int(tid, 16)
    low = value & 0xFFF
    if low == 0:
        return tid
    if low == 0x800:  # обновление: base + 0x800
        return f"{value & ~0xFFF:016X}"
    # DLC: base + 0x1000 + номер
    return f"{(value - 0x1000) & ~0xFFF:016X}"


class TitleDB:
    def __init__(self) -> None:
        self._titles: dict[str, TitleInfo] = {}
        self._by_name: dict[str, TitleInfo] | None = None
        self._by_name_src: dict[str, TitleInfo] | None = None  # из какой базы построен индекс
        self._lock = threading.Lock()
        self.source = "—"
        self.load()

    # ---- загрузка
    def load(self) -> None:
        for path, label in ((USER_DB, "обновлённая"), (BUNDLED_DB, "встроенная")):
            if path.exists():
                try:
                    data = _read_compact(path)
                except Exception as exc:  # noqa: BLE001
                    log.warning("Не удалось прочитать базу %s: %s", path, exc)
                    continue
                with self._lock:
                    self._titles = data
                self.source = label
                return
        self._titles = {}
        self.source = "не загружена"

    @property
    def needs_download(self) -> bool:
        return not self._titles

    def __len__(self) -> int:
        return len(self._titles)

    def get(self, tid: str) -> TitleInfo | None:
        tid = (tid or "").upper()
        info = self._titles.get(tid)
        if info is None and is_title_id(tid):
            info = self._titles.get(base_title_id(tid))
        return info

    def name(self, tid: str, default: str | None = None) -> str:
        info = self.get(tid)
        if info:
            return info.name
        return default if default is not None else tid

    def find_by_name(self, name: str) -> TitleInfo | None:
        """Игра по точному названию без учёта регистра и знаков: «Batman Arkham Asylum»
        найдёт «Batman: Arkham Asylum». Нужна, когда в имени папки нет Title ID."""
        key = _name_key(name)
        if not key:
            return None
        titles = self._titles
        if self._by_name is None or self._by_name_src is not titles:
            index: dict[str, TitleInfo] = {}
            for info in titles.values():
                index.setdefault(_name_key(info.name), info)
            self._by_name, self._by_name_src = index, titles
        return self._by_name.get(key)

    def search(self, query: str, limit: int = 50) -> list[TitleInfo]:
        q = query.strip().lower()
        if not q:
            return []
        result = []
        for info in self._titles.values():
            if q in info.name.lower() or info.title_id.lower().startswith(q):
                result.append(info)
                if len(result) >= limit * 4:
                    break
        result.sort(key=lambda i: (not i.name.lower().startswith(q), len(i.name)))
        return result[:limit]

    # ---- обновление
    def update_from_url(self, url: str, progress: Callable[[float, str], None] | None = None,
                        cancel: threading.Event | None = None) -> int:
        """Скачать и сконвертировать базу. Возвращает количество игр."""
        USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
        # Сжатый ответ в ~3,5 раза меньше (US.en.json: 26 МБ вместо 90).
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept-Encoding": "gzip"})
        fd, tmp_name = tempfile.mkstemp(prefix="titledb-", suffix=".json", dir=USER_DATA_DIR)
        os.close(fd)
        packed = tmp_name + ".gz"
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                gz = "gzip" in (resp.headers.get("Content-Encoding") or "").lower()
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(packed if gz else tmp_name, "wb") as out:
                    while True:
                        if cancel is not None and cancel.is_set():
                            raise InterruptedError("Обновление отменено")
                        chunk = resp.read(512 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if progress:
                            frac = done / total if total else 0.0
                            progress(frac * 0.85, f"Загрузка базы… {done // (1024 * 1024)} МБ")
            if gz:
                with gzip.open(packed, "rb") as src, open(tmp_name, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
            if progress:
                progress(0.9, "Обработка базы…")
            titles = import_titledb_file(Path(tmp_name))
            if not titles:
                raise ValueError("В загруженном файле не найдено ни одной игры")
            _write_compact(USER_DB, titles)
            with self._lock:
                self._titles = titles
            self.source = "обновлённая"
            if progress:
                progress(1.0, "Готово")
            return len(titles)
        finally:
            for f in (tmp_name, packed):
                try:
                    os.remove(f)
                except OSError:
                    pass

    def import_file(self, path: Path) -> int:
        titles = import_titledb_file(path)
        if not titles:
            raise ValueError("В файле не найдено ни одной игры")
        # Объединяем с текущей базой, чтобы не потерять уже известные названия.
        merged = dict(self._titles)
        merged.update(titles)
        _write_compact(USER_DB, merged)
        with self._lock:
            self._titles = merged
        self.source = "обновлённая"
        return len(titles)



# ---------------------------------------------------------------- формат файлов

def _read_compact(path: Path) -> dict[str, TitleInfo]:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        raw = json.load(fh)
    titles = {}
    for tid, value in raw.get("titles", {}).items():
        name, icon, publisher = (value + ["", "", ""])[:3]
        titles[tid] = TitleInfo(tid, name, icon or "", publisher or "")
    return titles


def _write_compact(path: Path, titles: dict[str, TitleInfo]) -> None:
    data = {"version": 1, "titles": {
        tid: [t.name, t.icon_url, t.publisher] for tid, t in sorted(titles.items())}}
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)


def _accept(titles: dict[str, TitleInfo], tid: str | None, name: str | None,
            icon: str | None = "", publisher: str | None = "") -> None:
    if not tid or not name or not is_title_id(tid):
        return
    tid = tid.upper()
    # В базе нужны только базовые игры (Title ID оканчивается на 000).
    if not tid.endswith("000"):
        return
    name = clean_name(name)
    current = titles.get(tid)
    if current:
        cur_s2 = _is_switch2(current.name)
        new_s2 = _is_switch2(name)
        if new_s2 and not cur_s2:
            return  # для Switch 1 предпочитаем обычное издание
        if cur_s2 == new_s2 and current.icon_url and not icon:
            return
        if cur_s2 == new_s2 and current.icon_url and len(current.name) <= len(name):
            return
    titles[tid] = TitleInfo(tid, name, icon or "", publisher or "")


def _is_switch2(name: str) -> bool:
    return "switch 2" in name.lower()


def clean_name(name: str) -> str:
    name = name.replace("™", "").replace("®", "").replace("©", "")
    return re.sub(r"\s{2,}", " ", name).strip()


def import_titledb_file(path: Path) -> dict[str, TitleInfo]:
    """Прочитать файл blawar/titledb или простой словарь Title ID → название.

    Файл blawar весит ~90 МБ, поэтому разбираем его по одной записи через
    raw_decode, не строя в памяти дерево всего документа.
    """
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
        text = fh.read()
    titles: dict[str, TitleInfo] = {}
    decoder = json.JSONDecoder()
    n = len(text)
    i = text.find("{")
    if i < 0:
        # Возможно, это список
        return titles
    i += 1
    ws = " \t\r\n,"
    while i < n:
        while i < n and text[i] in ws:
            i += 1
        if i >= n or text[i] == "}":
            break
        key, i = decoder.raw_decode(text, i)
        while i < n and text[i] in " \t\r\n:":
            i += 1
        value, i = decoder.raw_decode(text, i)
        if isinstance(value, dict):
            _accept(titles, value.get("id") or (key if is_title_id(str(key)) else None),
                    value.get("name"), value.get("iconUrl"), value.get("publisher"))
        elif isinstance(value, str) and is_title_id(str(key)):
            _accept(titles, key, value)
        elif isinstance(value, list) and value and is_title_id(str(key)):
            _accept(titles, key, str(value[0]), str(value[1]) if len(value) > 1 else "")
    return titles


# ---------------------------------------------------------------- обложки

class CoverCache:
    """Ленивая загрузка иконок игр в ~/.cache/nxdock/icons."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self._lock = threading.Lock()
        self._inflight: set[str] = set()

    def path_for(self, tid: str) -> Path:
        return self.cache_dir / f"{tid.upper()}.jpg"

    def cached(self, tid: str) -> Path | None:
        p = self.path_for(tid)
        return p if p.exists() and p.stat().st_size > 0 else None

    def fetch(self, tid: str, url: str) -> Path | None:
        """Блокирующая загрузка (вызывать из фонового потока)."""
        if not url:
            return None
        p = self.path_for(tid)
        if p.exists() and p.stat().st_size > 0:
            return p
        with self._lock:
            if tid in self._inflight:
                return None
            self._inflight.add(tid)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = resp.read(4 * 1024 * 1024)
            tmp = p.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(p)
            return p
        except Exception as exc:  # noqa: BLE001
            log.debug("Не удалось загрузить обложку %s: %s", tid, exc)
            return None
        finally:
            with self._lock:
                self._inflight.discard(tid)
