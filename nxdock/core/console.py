"""Модель консоли и цвета — выбираются в настройках, рисуются на странице подключения."""

from __future__ import annotations

MODELS = {
    "": "Не указана",
    "switch": "Nintendo Switch",
    "oled": "Nintendo Switch OLED",
    "lite": "Nintendo Switch Lite",
}

# Цвета Joy-Con (как в официальных названиях расцветок).
JOYCON_COLORS = {
    "neon-red": ("Неоновый красный", "#ff3c28"),
    "neon-blue": ("Неоновый синий", "#0ab9e6"),
    "grey": ("Серый", "#828282"),
    "white": ("Белый", "#e6e6e6"),
    "neon-yellow": ("Неоновый жёлтый", "#e6ff00"),
    "neon-green": ("Неоновый зелёный", "#1edc00"),
    "neon-pink": ("Неоновый розовый", "#ff3278"),
    "neon-purple": ("Неоновый фиолетовый", "#b400e6"),
    "neon-orange": ("Неоновый оранжевый", "#faa005"),
    "blue": ("Синий", "#4655f5"),
    "red": ("Красный", "#e10f00"),
    "pastel-pink": ("Пастельный розовый", "#ffafaf"),
    "pastel-yellow": ("Пастельный жёлтый", "#f5ff82"),
    "pastel-purple": ("Пастельный фиолетовый", "#f0cbeb"),
    "pastel-green": ("Пастельный зелёный", "#bcffc8"),
}

LITE_COLORS = {
    "turquoise": ("Бирюзовый", "#3cc8c8"),
    "yellow": ("Жёлтый", "#ffd200"),
    "grey": ("Серый", "#9a9a9a"),
    "coral": ("Коралловый", "#ff7d6e"),
    "blue": ("Синий", "#2d50e6"),
}


def short_name(model: str) -> str:
    """Подпись в боковой панели: «SWITCH OLED», «SWITCH LITE», «SWITCH»."""
    return {"oled": "SWITCH OLED", "lite": "SWITCH LITE"}.get(model, "SWITCH")


def hex_rgb(value: str) -> tuple[float, float, float]:
    v = value.lstrip("#")
    return tuple(int(v[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]
