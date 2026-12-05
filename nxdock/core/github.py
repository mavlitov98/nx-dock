"""Релизы GitHub: последняя версия, загрузка файлов с проверкой контрольной суммы.

Без токена GitHub разрешает 60 запросов в час, поэтому ответы кэшируются.
"""

from __future__ import annotations

import re

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import VERSION
from .ftp_client import Cancelled, FtpError
from .paths import CACHE_DIR

API = "https://api.github.com/repos/{repo}/releases/latest"
USER_AGENT = f"NXDock/{VERSION}"
CACHE_FILE = CACHE_DIR / "github_releases.json"
CACHE_TTL = 30 * 60
_lock = threading.Lock()


@dataclass
class Asset:
    name: str
    url: str
    size: int
    sha256: str = ""


@dataclass
class Release:
    repo: str
    tag: str
    name: str
    published: str
    body: str
    html_url: str
    assets: list[Asset]

    def asset(self, predicate: Callable[[str], bool]) -> Asset | None:
        return next((a for a in self.assets if predicate(a.name)), None)


def _parse(repo: str, d: dict) -> Release:
    assets = []
    for a in d.get("assets", []):
        digest = a.get("digest") or ""
        assets.append(Asset(a["name"], a["browser_download_url"], int(a.get("size", 0)),
                            digest.split(":", 1)[1] if digest.startswith("sha256:") else ""))
    return Release(repo, d.get("tag_name", ""), d.get("name") or d.get("tag_name", ""),
                   d.get("published_at", ""), d.get("body") or "", d.get("html_url", ""), assets)


def _load_cache() -> dict:
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def latest_release(repo: str, max_age: int = CACHE_TTL) -> Release:
    with _lock:
        cache = _load_cache()
    entry = cache.get(repo)
    if entry and time.time() - entry.get("t", 0) < max_age:
        return _parse(repo, entry["data"])
    req = urllib.request.Request(API.format(repo=repo), headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if entry:  # лимит запросов или сбой — показываем последнее известное
            return _parse(repo, entry["data"])
        if exc.code == 403:
            raise FtpError("GitHub временно ограничил запросы. Попробуйте через час.") from exc
        if exc.code == 404:
            raise FtpError(f"Репозиторий {repo} не найден или в нём нет релизов.") from exc
        raise FtpError(f"GitHub ответил ошибкой {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        if entry:
            return _parse(repo, entry["data"])
        raise FtpError("Нет доступа к GitHub. Проверьте подключение к интернету.") from exc
    keep = {k: data.get(k) for k in ("tag_name", "name", "published_at", "body", "html_url")}
    keep["assets"] = [{k: a.get(k) for k in ("name", "browser_download_url", "size", "digest")}
                      for a in data.get("assets", [])]
    with _lock:
        cache = _load_cache()
        cache[repo] = {"t": time.time(), "data": keep}
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache), encoding="utf-8")
        tmp.replace(CACHE_FILE)
    return _parse(repo, keep)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def download(asset: Asset, dest: Path, progress: Callable[[int, int], None] | None = None,
             cancel: threading.Event | None = None) -> Path:
    """Скачать файл релиза. Готовый файл с верной суммой повторно не качается."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and asset.sha256 and dest.stat().st_size == asset.size \
            and sha256_file(dest) == asset.sha256:
        if progress:
            progress(asset.size, asset.size)
        return dest
    part = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(asset.url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or asset.size or 0)
            done = 0
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                block = resp.read(256 * 1024)
                if not block:
                    break
                fh.write(block)
                h.update(block)
                done += len(block)
                if progress:
                    progress(done, total)
    except Cancelled:
        part.unlink(missing_ok=True)
        raise
    except (urllib.error.URLError, OSError) as exc:
        part.unlink(missing_ok=True)
        raise FtpError(f"Не удалось скачать {asset.name}: {exc}") from exc
    if asset.size and os.path.getsize(part) != asset.size:
        part.unlink(missing_ok=True)
        raise FtpError(f"Файл {asset.name} скачан не полностью. Попробуйте ещё раз.")
    if asset.sha256 and h.hexdigest() != asset.sha256:
        part.unlink(missing_ok=True)
        raise FtpError(f"Контрольная сумма {asset.name} не совпала — файл повреждён "
                       "или подменён. Обновление остановлено.")
    part.replace(dest)
    return dest


def version_key(v: str) -> tuple[int, ...]:
    """Числовые части версии: 'nxt-3.1.0' → (3, 1), '912ru' → (912,), 'v2.23.3' → (2, 23, 3)."""
    nums = [int(n) for n in re.findall(r"\d+", v or "")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def display_version(v: str) -> str:
    """Версия для показа: без префиксов вроде 'v' или 'nxt-'."""
    m = re.search(r"\d.*", v or "")
    return m.group(0) if m else (v or "")


def normalize_version(v: str) -> str:
    """'v1.2.0' → '1.2', '3.1|R3' / '3.1-R3' → '3.1.r3' — для сравнения на равенство."""
    v = v.strip().lower().lstrip("v").replace("|", ".").replace("-", ".").replace("_", ".")
    v = v.replace(" ", "")
    parts = [p for p in v.split(".") if p]
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)
