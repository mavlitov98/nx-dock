"""Каталог читов switch-cheats-db (github.com/HamletDuFromage/switch-cheats-db).

Для каждой игры в репозитории лежат:
  cheats/<TID>.json      — {BuildID: {"[Название]": "текст чита"}, "attribution": {...}}
  cheats_gfx/<TID>.json  — то же для графики и FPS
  versions/<TID>.json    — {"<версия>": BuildID, "latest": <версия>, "title": "..."}

Файлы небольшие, качаются по требованию и кэшируются на сутки.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import cheats
from .github import USER_AGENT
from .paths import CACHE_DIR

RAW = "https://raw.githubusercontent.com/HamletDuFromage/switch-cheats-db/master"
CACHE_TTL = 24 * 3600
_CACHE = CACHE_DIR / "cheatsdb"


@dataclass
class DbCheat:
    name: str  # как в файле: без скобок
    text: str  # блок целиком: заголовок и строки кода
    master: bool = False
    gfx: bool = False


@dataclass
class DbBuild:
    build_id: str
    versions: list[int] = field(default_factory=list)  # версии игры с этим Build ID
    cheats: list[DbCheat] = field(default_factory=list)


@dataclass
class GameCheats:
    title_id: str
    latest: int | None
    builds: list[DbBuild]  # новые версии первыми

    def build(self, bid: str) -> DbBuild | None:
        return next((b for b in self.builds if b.build_id == bid), None)


def _fetch_json(kind: str, tid: str, refresh: bool) -> dict:
    """JSON из репозитория (с кэшем); у игры без файла — пустой словарь."""
    path = _CACHE / kind / f"{tid}.json"
    if not refresh and path.exists() and time.time() - path.stat().st_mtime < CACHE_TTL:
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            pass
    req = urllib.request.Request(f"{RAW}/{kind}/{tid}.json", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        data = {}
    except OSError:
        if path.exists():  # нет сети — берём старый кэш
            return json.loads(path.read_text("utf-8"))
        raise
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    return data


def _parse(raw: dict, gfx: bool) -> dict[str, list[DbCheat]]:
    out: dict[str, list[DbCheat]] = {}
    for bid, items in raw.items():
        if not cheats.is_build_id(bid) or not isinstance(items, dict):
            continue  # «attribution» и прочее
        lst = []
        for key, text in items.items():
            parsed = cheats.parse_cheats(text)
            if not parsed:
                continue
            c = parsed[0]
            lst.append(DbCheat(c.name, text.strip() + "\n", c.master, gfx))
        if lst:
            out[bid.upper()] = lst
    return out


def fetch(tid: str, refresh: bool = False) -> GameCheats:
    """Читы игры по всем Build ID (блокирующий вызов — из фонового потока)."""
    tid = tid.upper()
    main = _parse(_fetch_json("cheats", tid, refresh), False)
    gfx = _parse(_fetch_json("cheats_gfx", tid, refresh), True)
    versions = _fetch_json("versions", tid, refresh) if (main or gfx) else {}

    by_bid: dict[str, list[int]] = {}
    for ver, bid in versions.items():
        if ver.isdigit() and isinstance(bid, str):
            by_bid.setdefault(bid.upper(), []).append(int(ver))
    builds = []
    for bid in dict.fromkeys([*main, *gfx]):
        builds.append(DbBuild(bid, sorted(by_bid.get(bid, [])),
                              main.get(bid, []) + gfx.get(bid, [])))
    # Новые версии первыми; Build ID без известной версии — в конце.
    builds.sort(key=lambda b: max(b.versions) if b.versions else -1, reverse=True)
    latest = versions.get("latest")
    return GameCheats(tid, latest if isinstance(latest, int) else None, builds)


def version_label(versions: list[int], latest: int | None) -> str:
    """«v983040 · последняя», «v0 · без обновлений», «v262144–v393216»."""
    if not versions:
        return "Версия неизвестна"
    text = f"v{versions[0]}" if len(versions) == 1 else f"v{versions[0]}–v{versions[-1]}"
    if latest is not None and latest in versions:
        text += " · последняя"
    elif versions == [0]:
        text += " · без обновлений"
    return text


def merge(existing: str, new: list[DbCheat]) -> tuple[str, int]:
    """Добавить в файл читов недостающие (по названию); → (текст, сколько добавлено)."""
    have = {c.name for c in cheats.parse_cheats(existing)}
    add = [c for c in new if c.name not in have]
    parts = [existing.rstrip()] if existing.strip() else []
    parts += [c.text.rstrip() for c in add]
    return "\n\n".join(parts) + "\n", len(add)
