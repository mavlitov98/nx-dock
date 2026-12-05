"""Общий контекст приложения, доступный всем страницам."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from ..core.paths import CACHE_DIR
from ..core.session import Session
from ..core.settings import Settings
from ..core.titledb import CoverCache, TitleDB
from ..core.transfers import TransferManager

if TYPE_CHECKING:
    from .window import MainWindow


@dataclass
class AppContext:
    settings: Settings
    session: Session
    transfers: TransferManager
    titledb: TitleDB
    covers: CoverCache
    window: "MainWindow | None" = None

    @classmethod
    def create(cls) -> "AppContext":
        settings = Settings.load()
        session = Session(settings)
        transfers = TransferManager(session.new_client, session.connection_lost)
        session.is_busy = lambda: bool(transfers.active_jobs())
        return cls(settings, session, transfers, TitleDB(), CoverCache(CACHE_DIR / "icons"))

    # ---- удобные обёртки
    def toast(self, text: str, timeout: int = 3) -> None:
        if self.window is not None:
            self.window.toast(text, timeout)

    def name_of(self, tid: str) -> str | None:
        info = self.titledb.get(tid)
        return info.name if info else None

    def navigate(self, page: str) -> None:
        if self.window is not None:
            self.window.show_page(page)

    def open_in_files(self, remote_dir: str) -> None:
        """Открыть папку консоли в двухпанельном менеджере."""
        if self.window is not None:
            self.window.show_page("files")
            self.window.files_page.remote.navigate(remote_dir)

    def require_connection(self, action: Callable[[], None]) -> None:
        if self.session.is_connected:
            action()
        else:
            self.toast("Сначала подключитесь к консоли")
            self.navigate("connect")
