"""Рисунок консоли выбранной модели и цвета (GtkSnapshot, без готовых картинок)."""

from __future__ import annotations

from gi.repository import Gdk, Graphene, Gsk, Gtk

from ..core.console import JOYCON_COLORS, LITE_COLORS, hex_rgb

BODY = (0.17, 0.18, 0.20)
SCREEN = (0.05, 0.06, 0.08)
BUTTON = (0.11, 0.11, 0.12)

# Размеры в миллиметрах (пропорции настоящих консолей).
SIZES = {
    "switch": (239.0, 102.0),
    "oled": (242.0, 102.0),
    "lite": (208.0, 91.0),
}
JOYCON_W = 36.0


def _rgba(rgb, a: float = 1.0) -> Gdk.RGBA:
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = rgb[0], rgb[1], rgb[2], a
    return c


def _shade(rgb, k: float):
    """k > 0 — светлее, k < 0 — темнее."""
    if k >= 0:
        return tuple(c + (1 - c) * k for c in rgb)
    return tuple(c * (1 + k) for c in rgb)


def _rect(x, y, w, h) -> Graphene.Rect:
    return Graphene.Rect().init(x, y, w, h)


def _rounded(x, y, w, h, tl, tr, br, bl) -> Gsk.RoundedRect:
    # init() у RoundedRect заполняет сам объект; возвращаемое значение в PyGObject — мусор.
    sz = lambda r: Graphene.Size().init(r, r)  # noqa: E731
    rr = Gsk.RoundedRect()
    rr.init(_rect(x, y, w, h), sz(tl), sz(tr), sz(br), sz(bl))
    return rr


def _fill(snap, x, y, w, h, radii, rgb, gradient: bool = False, alpha: float = 1.0) -> None:
    """Скруглённый прямоугольник: сплошной или с лёгким вертикальным градиентом."""
    snap.push_rounded_clip(_rounded(x, y, w, h, *radii))
    if gradient:
        top, bottom = Gsk.ColorStop(), Gsk.ColorStop()
        top.offset, top.color = 0.0, _rgba(_shade(rgb, 0.12), alpha)
        bottom.offset, bottom.color = 1.0, _rgba(_shade(rgb, -0.12), alpha)
        snap.append_linear_gradient(_rect(x, y, w, h), Graphene.Point().init(0, y),
                                    Graphene.Point().init(0, y + h), [top, bottom])
    else:
        snap.append_color(_rgba(rgb, alpha), _rect(x, y, w, h))
    snap.pop()


def _circle(snap, x, y, r, rgb=BUTTON) -> None:
    _fill(snap, x - r, y - r, 2 * r, 2 * r, (r, r, r, r), rgb)


def _stick(snap, x, y, r=7.0) -> None:
    _circle(snap, x, y, r)
    _circle(snap, x, y, r * 0.62, _shade(BUTTON, 0.18))


def _diamond(snap, x, y, gap=6.5, r=3.0) -> None:
    for dx, dy in ((0, -gap), (gap, 0), (0, gap), (-gap, 0)):
        _circle(snap, x + dx, y + dy, r)


def _screen(snap, x, y, w, h) -> None:
    _fill(snap, x, y, w, h, (2, 2, 2, 2), SCREEN)
    # Блик по диагонали.
    snap.push_rounded_clip(_rounded(x, y, w, h, 2, 2, 2, 2))
    stops = []
    for off, a in ((0.0, 0.10), (0.5, 0.02), (1.0, 0.0)):
        st = Gsk.ColorStop()
        st.offset, st.color = off, _rgba((1, 1, 1), a)
        stops.append(st)
    snap.append_linear_gradient(_rect(x, y, w, h), Graphene.Point().init(x, y),
                                Graphene.Point().init(x + w * 0.6, y + h), stops)
    snap.pop()


class ConsoleArt(Gtk.Widget):
    def __init__(self, width: int = 260, height: int = 112):
        super().__init__()
        self.set_size_request(width, height)
        self.model = "switch"
        self.left = "neon-red"
        self.right = "neon-blue"
        self.lite = "turquoise"

    def set_console(self, model: str, left: str, right: str, lite: str) -> None:
        self.model, self.left, self.right, self.lite = model or "switch", left, right, lite
        self.queue_draw()

    # ------------------------------------------------------------ рисование
    def do_snapshot(self, snap: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        mw, mh = SIZES.get(self.model, SIZES["switch"])
        pad = 6
        scale = min((width - 2 * pad) / mw, (height - 2 * pad) / mh)
        snap.save()
        snap.translate(Graphene.Point().init((width - mw * scale) / 2, (height - mh * scale) / 2))
        snap.scale(scale, scale)
        # Тень под консолью.
        _fill(snap, 4, mh - 3, mw - 8, 8, (mw / 2, mw / 2, mw / 2, mw / 2), (0, 0, 0), alpha=0.18)
        if self.model == "lite":
            self._draw_lite(snap, mw, mh)
        else:
            self._draw_switch(snap, mw, mh)
        snap.restore()

    def _draw_switch(self, snap, mw, mh) -> None:
        left = hex_rgb(JOYCON_COLORS.get(self.left, JOYCON_COLORS["neon-red"])[1])
        right = hex_rgb(JOYCON_COLORS.get(self.right, JOYCON_COLORS["neon-blue"])[1])
        jw = JOYCON_W
        bw = mw - 2 * jw

        _fill(snap, jw - 1, 0, bw + 2, mh, (3, 3, 3, 3), BODY, gradient=True)
        if self.model == "oled":
            _screen(snap, jw + 6, 6, bw - 12, mh - 12)
        else:
            _screen(snap, jw + 15, 10, bw - 30, mh - 20)

        # Joy-Con: внешние углы сильно скруглены.
        _fill(snap, 0, 0, jw, mh, (18, 2, 2, 18), left, gradient=True)
        _fill(snap, mw - jw, 0, jw, mh, (2, 18, 18, 2), right, gradient=True)

        lx, rx = jw / 2 + 1, mw - jw / 2 - 1
        _stick(snap, lx, 30)
        _diamond(snap, lx, 62)
        snap.append_color(_rgba(BUTTON), _rect(jw - 10, 11, 6, 1.6))  # «−»
        _diamond(snap, rx, 30)
        _stick(snap, rx, 62)
        snap.append_color(_rgba(BUTTON), _rect(mw - jw + 4, 11, 6, 1.6))  # «+»
        snap.append_color(_rgba(BUTTON), _rect(mw - jw + 6.2, 8.8, 1.6, 6))
        _fill(snap, lx + 5, 78, 4.4, 4.4, (0.8, 0.8, 0.8, 0.8), BUTTON)  # снимок экрана
        _circle(snap, rx - 7, 80, 2.6)  # HOME

    def _draw_lite(self, snap, mw, mh) -> None:
        body = hex_rgb(LITE_COLORS.get(self.lite, LITE_COLORS["turquoise"])[1])
        _fill(snap, 0, 0, mw, mh, (22, 22, 22, 22), body, gradient=True)
        sw = 128
        sx = (mw - sw) / 2
        _fill(snap, sx, 6, sw, mh - 12, (3, 3, 3, 3), BODY)  # чёрная панель вокруг экрана
        _screen(snap, sx + 6, 10, sw - 12, mh - 20)

        lx, rx = sx / 2 + 1, mw - sx / 2 - 1
        _stick(snap, lx, 27, 6.5)
        snap.append_color(_rgba(BUTTON), _rect(lx - 2.3, 50, 4.6, 15))  # крестовина
        snap.append_color(_rgba(BUTTON), _rect(lx - 7.5, 55.2, 15, 4.6))
        _diamond(snap, rx, 32, 6, 2.8)
        _stick(snap, rx, 60, 6.5)
        _fill(snap, lx + 4, 76, 4, 4, (0.8, 0.8, 0.8, 0.8), BUTTON)
        _circle(snap, rx - 6, 78, 2.4)
