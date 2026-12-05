"""Читы Atmosphere: atmosphere/contents/<TID>/cheats/<BuildID>.txt.

Формат файла читов: блоки ``[Название]`` (обычный чит) и ``{Название}``
(мастер-код, включён всегда), за которыми идут строки опкодов.

Какие читы включены при запуске игры, Atmosphere читает из
``cheats/toggles.txt`` (один файл на игру): ``[Название]`` и ``true``/``false``.
Читы, которых нет в toggles.txt, получают состояние по умолчанию из настройки
``dmnt_cheats_enabled_by_default`` (в Atmosphere по умолчанию — включены).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TOGGLES_FILE = "toggles.txt"
NAME_MAX = 0x40  # readable_name в dmnt
_BID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")
_BID_IN_NAME = re.compile(r"([0-9A-Fa-f]{16})")


@dataclass
class Cheat:
    name: str
    master: bool = False
    lines: list[str] = field(default_factory=list)


@dataclass
class CheatFile:
    build_id: str
    path: str
    cheats: list[Cheat]

    @property
    def toggleable(self) -> list[Cheat]:
        return [c for c in self.cheats if not c.master]


def is_build_id(text: str) -> bool:
    return bool(_BID_RE.match(text))


def build_id_from_filename(filename: str) -> str | None:
    stem = filename.rsplit(".", 1)[0]
    if is_build_id(stem):
        return stem.upper()
    m = _BID_IN_NAME.search(stem)
    return m.group(1).upper() if m else None


def parse_cheats(text: str) -> list[Cheat]:
    cheats: list[Cheat] = []
    current: Cheat | None = None
    for raw in text.splitlines():
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        if (line.startswith("[") and line.endswith("]")) or \
                (line.startswith("{") and line.endswith("}")):
            name = line[1:-1].strip()[:NAME_MAX - 1]
            current = Cheat(name, master=line.startswith("{"))
            cheats.append(current)
        elif current is not None:
            current.lines.append(line)
    # Заголовки без кода (например, разделители «--- Раздел ---») Atmosphere тоже показывает,
    # но включать в них нечего — оставляем только читы с кодом.
    return [c for c in cheats if c.lines]


def parse_toggles(text: str) -> dict[str, bool]:
    result: dict[str, bool] = {}
    # Формат: [Название]<пробелы>значение; название может содержать пробелы.
    for m in re.finditer(r"\[([^\]]*)\]\s*(\S+)", text):
        name = m.group(1)[:NAME_MAX - 1]
        value = m.group(2).lower()
        if value in ("1", "true", "on"):
            result[name] = True
        elif value in ("0", "false", "off"):
            result[name] = False
    return result


def render_toggles(toggles: dict[str, bool]) -> str:
    lines = []
    for name, on in toggles.items():
        lines.append(f"[{name}]")
        lines.append("true" if on else "false")
        lines.append("")
    return "\n".join(lines)


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")
