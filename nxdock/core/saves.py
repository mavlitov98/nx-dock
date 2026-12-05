"""Поиск сохранений на консоли.

Поддерживаемые источники:
* DBI — виртуальная папка сохранений в корне FTP (имя содержит «save»);
* JKSV — sdmc:/JKSV/<Игра>/<резервные копии>;
* Checkpoint — sdmc:/switch/Checkpoint/saves/<TID> <Игра>/<резервные копии>.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .ftp_client import FtpClient
from .paths import rjoin
from .titledb import is_title_id

_TID_IN_NAME = re.compile(r"([0-9A-Fa-f]{16})")


@dataclass
class SaveSource:
    key: str
    title: str
    path: str


@dataclass
class SaveGame:
    name: str
    path: str
    source: SaveSource
    title_id: str = ""
    items: int = 0


def detect_sources(client: FtpClient, sd_root: str) -> list[SaveSource]:
    sources: list[SaveSource] = []
    try:
        root_entries = client.list_dir("/")
    except Exception:  # noqa: BLE001
        root_entries = []
    for e in root_entries:
        if e.is_dir and "save" in e.name.lower():
            sources.append(SaveSource("dbi", f"DBI · {e.name}", e.path))

    def sd(rel: str) -> str:
        return rjoin(sd_root, rel)

    try:
        sd_entries = {e.name.lower(): e for e in client.list_dir(sd_root)}
    except Exception:  # noqa: BLE001
        sd_entries = {}
    if "jksv" in sd_entries and sd_entries["jksv"].is_dir:
        sources.append(SaveSource("jksv", "JKSV", sd_entries["jksv"].path))
    cp = sd("switch/Checkpoint/saves")
    try:
        client.list_dir(cp)
        sources.append(SaveSource("checkpoint", "Checkpoint", cp))
    except Exception:  # noqa: BLE001
        pass
    return sources


def list_games(client: FtpClient, source: SaveSource, name_of) -> list[SaveGame]:
    games = []
    for e in client.list_dir(source.path):
        if not e.is_dir:
            continue
        tid = ""
        m = _TID_IN_NAME.search(e.name)
        if m and is_title_id(m.group(1)):
            tid = m.group(1).upper()
        name = e.name
        if tid:
            known = name_of(tid)
            if known:
                name = known
            else:
                rest = e.name.replace(m.group(1), "").strip(" -_[]()")
                name = rest or e.name
        games.append(SaveGame(name=name, path=e.path, source=source, title_id=tid))
    games.sort(key=lambda g: g.name.lower())
    return games
