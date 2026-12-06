"""Анализ места на SD-карте: категории, крупные папки и файлы."""

from __future__ import annotations

import threading

import gi

gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Adw, Gdk, GLib, Graphene, Gsk, Gtk  # noqa: E402

from ..core import space
from ..core.ftp_client import Cancelled, friendly_error
from ..core.paths import human_size, rparent
from ..core.tasks import run_async
from .context import AppContext
from .widgets import button, card, clamp, disconnected_status, label, page_head


class UsageBar(Gtk.Widget):
    """Горизонтальная диаграмма долей категорий со скруглёнными краями (рисуется через
    Gtk.Snapshot — без зависимости от pycairo)."""

    def __init__(self) -> None:
        super().__init__(hexpand=True)
        self.set_size_request(-1, 20)
        self.parts: list[tuple[float, tuple[float, float, float]]] = []

    def set_parts(self, parts: list[tuple[float, tuple[float, float, float]]]) -> None:
        self.parts = parts
        self.queue_draw()

    @staticmethod
    def _rgba(r: float, g: float, b: float, a: float = 1.0) -> Gdk.RGBA:
        c = Gdk.RGBA()
        c.red, c.green, c.blue, c.alpha = r, g, b, a
        return c

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        if width <= 0 or height <= 0:
            return
        full = Graphene.Rect().init(0, 0, width, height)
        clip = Gsk.RoundedRect()
        clip.init_from_rect(full, height / 2)
        snapshot.push_rounded_clip(clip)
        snapshot.append_color(self._rgba(1, 1, 1, 0.06), full)
        x = 0.0
        gap = self._rgba(0.06, 0.08, 0.11)
        for frac, (red, green, blue) in self.parts:
            w = frac * width
            snapshot.append_color(self._rgba(red, green, blue),
                                  Graphene.Rect().init(x, 0, max(w, 1.5), height))
            x += w
            snapshot.append_color(gap, Graphene.Rect().init(x - 1, 0, 2, height))
        snapshot.pop()


class SpacePage(Gtk.Box):
    def __init__(self, ctx: AppContext):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.ctx = ctx
        self.tree: space.Node | None = None
        self.current: space.Node | None = None
        self._cancel: threading.Event | None = None
        for side in ("top", "start", "end"):
            getattr(self, f"set_margin_{side}")(24)

        header, self.subtitle, actions = page_head(
            "Место на SD", "Что занимает карту: игры, альбом, моды, homebrew")
        self.scan_btn = button("Анализировать", "system-search-symbolic", ("sm-primary",),
                               on_click=lambda _b: self._toggle_scan())
        actions.append(self.scan_btn)
        self.append(header)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        self.stack.add_named(disconnected_status(ctx), "offline")
        intro = Adw.StatusPage(icon_name="media-flash-symbolic", title="Анализ SD-карты",
                               description="NX Dock обойдёт все папки карты и покажет, что "
                                           "занимает место. На большой карте это займёт "
                                           "одну-две минуты.")
        intro.add_css_class("sm-empty")
        self.stack.add_named(intro, "intro")

        scanning = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        sp = Adw.Spinner()
        sp.set_size_request(48, 48)
        scanning.append(sp)
        scanning.append(label("Сканируем SD-карту…", ("sm-tile-value",), xalign=0.5))
        self.scan_label = label("", ("sm-dim",), xalign=0.5)
        scanning.append(self.scan_label)
        self.stack.add_named(scanning, "scanning")
        self.stack.add_named(self._build_result(), "result")
        self.append(self.stack)

        ctx.session.connect("state-changed", lambda *_a: self._sync())
        self._sync()

    # ------------------------------------------------------------ разметка результата
    def _build_result(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.set_margin_bottom(24)

        summary, _h = card("Занято на карте", "", "media-flash-symbolic")
        self.total_label = label("", ("sm-hero-title",))
        summary.append(self.total_label)
        self.counts_label = label("", ("sm-dim",))
        summary.append(self.counts_label)
        self.bar = UsageBar()
        summary.append(self.bar)
        self.legend = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=4,
                                  min_children_per_line=1, column_spacing=18, row_spacing=10,
                                  homogeneous=True)
        summary.append(self.legend)
        content.append(summary)

        folders, head = card("Папки", "Нажмите на папку, чтобы открыть её содержимое",
                             "folder-symbolic", "yellow")
        self.up_btn = button(icon="go-up-symbolic", css=("flat", "circular"), tooltip="Вверх",
                             on_click=lambda _b: self._go_up())
        self.up_btn.set_valign(Gtk.Align.CENTER)
        head.append(self.up_btn)
        self.open_btn = button("В Файлах", "folder-open-symbolic", ("flat",),
                               tooltip="Открыть эту папку в менеджере файлов",
                               on_click=lambda _b: self._open(self.current))
        self.open_btn.set_valign(Gtk.Align.CENTER)
        head.append(self.open_btn)
        self.crumb = label("", ("sm-chip", "sm-mono"), ellipsize=True)
        self.crumb.set_halign(Gtk.Align.START)
        folders.append(self.crumb)
        self.folder_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.folder_list.add_css_class("boxed-list")
        self.folder_list.connect("row-activated", self._on_folder_row)
        folders.append(self.folder_list)
        content.append(folders)

        files, _h = card("Самые большие файлы", "", "text-x-generic-symbolic", "red")
        self.file_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.file_list.add_css_class("boxed-list")
        files.append(self.file_list)
        content.append(files)

        sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        sw.set_child(clamp(content, 1000))
        return sw

    # ------------------------------------------------------------ сканирование
    def _sync(self) -> None:
        ready = self.ctx.session.sd_ready
        if not ready and self._cancel is not None:
            self._cancel.set()
        if not ready:
            self.stack.set_visible_child_name("offline")
        elif self._cancel is None:
            self.stack.set_visible_child_name("result" if self.tree else "intro")
        self.scan_btn.set_sensitive(ready)

    def _toggle_scan(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
            return
        if not self.ctx.session.sd_ready:
            return
        cancel = self._cancel = threading.Event()
        root = self.ctx.session.sd_root
        self.stack.set_visible_child_name("scanning")
        self.scan_label.set_text("")
        self._set_scan_button(True)
        # Отдельное соединение: анализ идёт долго и не должен мешать остальным разделам.
        client = self.ctx.session.new_client()

        def progress(dirs: int, files: int, total: int) -> None:
            text = f"Папок: {dirs} · файлов: {files} · {human_size(total)}"
            GLib.idle_add(lambda: (self.scan_label.set_text(text), False)[1])

        def work() -> space.Node:
            try:
                client.connect()
                return space.scan(client, root, progress, cancel)
            finally:
                client.close()

        def done(tree: space.Node) -> None:
            self._cancel = None
            self.tree = tree
            self._set_scan_button(False)
            self._show_tree(tree)
            self.stack.set_visible_child_name("result")

        def fail(exc: BaseException) -> None:
            self._cancel = None
            self._set_scan_button(False)
            self._sync()
            if not isinstance(exc, Cancelled):
                self.ctx.toast(f"Анализ прерван: {friendly_error(exc)}", 5)

        run_async(work, done, fail)

    def _set_scan_button(self, scanning: bool) -> None:
        content = self.scan_btn.get_child()
        content.set_label("Остановить" if scanning else ("Обновить" if self.tree else
                                                         "Анализировать"))
        content.set_icon_name("media-playback-stop-symbolic" if scanning else "system-search-symbolic")
        for c in ("sm-primary", "sm-soft"):
            self.scan_btn.remove_css_class(c)
        self.scan_btn.add_css_class("sm-soft" if scanning else "sm-primary")

    # ------------------------------------------------------------ вывод
    def _show_tree(self, tree: space.Node) -> None:
        self.total_label.set_text(human_size(tree.size))
        dirs = self._count_dirs(tree)
        self.counts_label.set_text(f"{tree.files} файлов в {dirs} папках")
        cats = space.categories(tree)
        total = max(tree.size, 1)
        self.bar.set_parts([(c.size / total, space.COLORS[c.key]) for c in cats])
        self.legend.remove_all()
        for c in sorted(cats, key=lambda c: c.size, reverse=True):
            item = Gtk.Box(spacing=8)
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("sm-legend-dot")
            dot.add_css_class(c.color)
            item.append(dot)
            t = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            t.append(label(c.title, ("heading",)))
            pct = c.size * 100 / total
            share = "<1%" if pct < 1 else f"{pct:.0f}%"
            t.append(label(f"{human_size(c.size)} · {share}", ("sm-dim", "caption")))
            item.append(t)
            self.legend.append(item)
        self._show_folder(tree)
        self.file_list.remove_all()
        for n in space.largest_files(tree, 12):
            row = Adw.ActionRow(title=n.name, subtitle=n.rel.rsplit("/", 1)[0] if "/" in n.rel
                                else "корень SD")
            row.set_title_lines(1)
            row.set_subtitle_lines(1)
            row.add_suffix(label(human_size(n.size), ("sm-chip",)))
            b = button(icon="folder-open-symbolic", css=("flat",), tooltip="Показать в Файлах",
                       on_click=lambda _b, n=n: self._open(n.parent))
            b.set_valign(Gtk.Align.CENTER)
            row.add_suffix(b)
            self.file_list.append(row)

    @staticmethod
    def _count_dirs(tree: space.Node) -> int:
        count, stack = 0, [tree]
        while stack:
            n = stack.pop()
            for c in n.children:
                if c.is_dir:
                    count += 1
                    stack.append(c)
        return count

    def _show_folder(self, node: space.Node) -> None:
        self.current = node
        self.crumb.set_text("/" + node.rel if node.rel else "Корень SD-карты")
        self.up_btn.set_sensitive(node.parent is not None)
        self.folder_list.remove_all()
        children = node.sorted_children()
        biggest = max((c.size for c in children), default=1) or 1
        for c in children[:60]:
            row = Adw.ActionRow(title=c.name, activatable=c.is_dir)
            row.node = c
            row.set_title_lines(1)
            sub = f"{c.files} файлов" if c.is_dir else "файл"
            row.set_subtitle(sub)
            icon = "folder-symbolic" if c.is_dir else "text-x-generic-symbolic"
            row.add_prefix(Gtk.Image.new_from_icon_name(icon))
            bar = Gtk.ProgressBar(fraction=c.size / biggest, valign=Gtk.Align.CENTER)
            bar.add_css_class("sm-size-bar")
            bar.set_size_request(140, -1)
            row.add_suffix(bar)
            size = label(human_size(c.size), ("sm-mono",), xalign=1.0)
            size.set_width_chars(9)
            row.add_suffix(size)
            if c.is_dir:
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            self.folder_list.append(row)
        if len(children) > 60:
            self.folder_list.append(Adw.ActionRow(
                title=f"…и ещё {len(children) - 60}", subtitle="Показаны самые большие"))

    def _on_folder_row(self, _lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        node = getattr(row, "node", None)
        if node is not None and node.is_dir:
            self._show_folder(node)

    def _go_up(self) -> None:
        if self.current is not None and self.current.parent is not None:
            self._show_folder(self.current.parent)

    def _open(self, node: space.Node | None) -> None:
        if node is None:
            return
        path = node.path if node.is_dir else rparent(node.path)
        self.ctx.open_in_files(path)
