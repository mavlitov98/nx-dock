"""Анализ занятого места на SD-карте: дерево папок с размерами и категории."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable

from .ftp_client import Cancelled, FtpClient


@dataclass
class Node:
    name: str
    path: str
    rel: str
    is_dir: bool
    size: int = 0
    files: int = 0
    children: list["Node"] = field(default_factory=list)
    parent: "Node | None" = field(default=None, repr=False)

    def sorted_children(self) -> list["Node"]:
        return sorted(self.children, key=lambda n: n.size, reverse=True)


@dataclass
class Category:
    key: str
    title: str
    color: str          # класс цвета в style.css и цвет на диаграмме
    size: int = 0


# Цвета сегментов диаграммы (RGB 0..1) по ключу категории.
CATEGORY_DEFS = [
    ("games", "Игры и обновления", "red", (1.0, 0.29, 0.23)),
    ("album", "Альбом", "blue", (0.07, 0.71, 0.92)),
    ("mods", "Моды и патчи", "yellow", (1.0, 0.78, 0.2)),
    ("homebrew", "Homebrew", "green", (0.24, 0.84, 0.5)),
    ("cfw", "CFW и настройки", "purple", (0.66, 0.48, 1.0)),
    ("emummc", "emuMMC", "orange", (1.0, 0.56, 0.2)),
    ("saves", "Сохранения", "teal", (0.2, 0.85, 0.8)),
    ("system", "Данные Nintendo", "pink", (1.0, 0.45, 0.7)),
    ("other", "Прочее", "gray", (0.55, 0.58, 0.65)),
]
COLORS = {k: rgb for k, _t, _c, rgb in CATEGORY_DEFS}


def category_of(rel: str) -> str:
    p = rel.lower().strip("/")
    first = p.split("/", 1)[0]
    if p.startswith("nintendo/contents"):
        return "games"
    if p.startswith("nintendo/album"):
        return "album"
    if first == "nintendo":
        return "system"
    if p.startswith(("atmosphere/contents", "atmosphere/exefs_patches", "atmosphere/kip_patches")) \
            or first in ("saltysd", "mods", "themes"):
        return "mods"
    if first == "switch" or p.endswith(".nro"):
        return "homebrew"
    if first in ("atmosphere", "bootloader", "config", "warmboot_mariko") \
            or p in ("payload.bin", "exosphere.ini", "hbmenu.nro", "boot.dat", "boot.ini"):
        return "cfw"
    if first == "emummc":
        return "emummc"
    if first in ("jksv", "checkpoint", "saves"):
        return "saves"
    return "other"


def scan(client: FtpClient, root: str, progress: Callable[[int, int, int], None] | None = None,
         cancel: threading.Event | None = None) -> Node:
    """Обойти SD-карту. progress(папок, файлов, байт) вызывается из этого потока."""
    tree = Node("SD", root, "", True)
    stack = [tree]
    dirs = files = total = 0
    while stack:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        node = stack.pop()
        try:
            entries = client.list_dir(node.path)
        except Exception as exc:  # noqa: BLE001
            if "550" in str(exc):
                continue  # нет доступа к папке — пропускаем
            raise
        dirs += 1
        for e in entries:
            rel = f"{node.rel}/{e.name}" if node.rel else e.name
            child = Node(e.name, e.path, rel, e.is_dir, 0 if e.is_dir else e.size,
                         0 if e.is_dir else 1, parent=node)
            node.children.append(child)
            if e.is_dir:
                stack.append(child)
            else:
                files += 1
                total += e.size
        if progress and dirs % 10 == 0:
            progress(dirs, files, total)
    _sum(tree)
    if progress:
        progress(dirs, files, total)
    return tree


def _sum(node: Node) -> None:
    # Итеративно: глубина дерева на SD бывает большой.
    order: list[Node] = []
    stack = [node]
    while stack:
        n = stack.pop()
        order.append(n)
        stack.extend(c for c in n.children if c.is_dir)
    for n in reversed(order):
        n.size = sum(c.size for c in n.children)
        n.files = sum(c.files for c in n.children)


def categories(tree: Node) -> list[Category]:
    """Размеры по категориям. Папки делятся до уровня, где категория однозначна."""
    sizes = {k: 0 for k, *_r in CATEGORY_DEFS}
    stack = [tree]
    while stack:
        n = stack.pop()
        for c in n.children:
            if c.is_dir and c.rel.lower() in ("nintendo", "atmosphere"):
                stack.append(c)  # внутри разные категории
            else:
                sizes[category_of(c.rel)] += c.size
    return [Category(k, t, color, sizes[k]) for k, t, color, _rgb in CATEGORY_DEFS if sizes[k] > 0]


def largest_files(tree: Node, limit: int = 15) -> list[Node]:
    result: list[Node] = []
    stack = [tree]
    while stack:
        n = stack.pop()
        for c in n.children:
            if c.is_dir:
                stack.append(c)
            else:
                result.append(c)
    result.sort(key=lambda n: n.size, reverse=True)
    return result[:limit]
