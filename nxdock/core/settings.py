"""Хранение настроек приложения в ~/.config/nxdock/settings.json."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from .paths import CONFIG_DIR, default_backup_dir, legacy_backup_dir

SETTINGS_FILE = CONFIG_DIR / "settings.json"

TITLEDB_URL_DEFAULT = "https://raw.githubusercontent.com/blawar/titledb/master/US.en.json"


@dataclass
class Settings:
    host: str = "192.168.0.100"
    port: int = 5000
    username: str = ""
    password: str = ""
    remember_password: bool = True
    auto_connect: bool = False
    auto_reconnect: bool = True
    passive_mode: bool = True
    # Корень SD-карты на FTP-сервере. Пусто = определять автоматически
    # (DBI показывает SD-карту как «1: SD Card», другие серверы — как «/»).
    sd_root: str = ""
    local_dir: str = str(Path.home())
    backup_dir: str = field(default_factory=lambda: str(default_backup_dir()))
    titledb_url: str = TITLEDB_URL_DEFAULT
    download_covers: bool = True
    recent_hosts: list = field(default_factory=list)
    # Что входит в резервную копию SD (имена в корне карты). Пусто = по умолчанию.
    sd_backup_folders: list = field(default_factory=list)
    # Не заменять настройки пользователя при обновлении Ultra NX (preserve.txt сборки).
    ultranx_keep_settings: bool = True
    show_system_mods: bool = False
    transport: str = "ftp"  # ftp — Wi-Fi (FTP-сервер DBI), usb — кабель (MTP-соединение DBI)

    # ---- загрузка / сохранение ----
    @classmethod
    def load(cls) -> "Settings":
        try:
            raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in raw.items() if k in known}
        try:
            s = cls(**data)
        except TypeError:
            return cls()
        try:
            s.port = int(s.port)
        except (TypeError, ValueError):
            s.port = 5000
        s._migrate_backup_dir()
        return s

    def _migrate_backup_dir(self) -> None:
        """Бэкапы старой версии лежали в ~/Документы/SwitchManager — переносим в NX Dock."""
        old, new = legacy_backup_dir(), default_backup_dir()
        if Path(self.backup_dir).expanduser() != old:
            return
        if old.is_dir() and not new.exists():
            try:
                old.rename(new)
            except OSError:
                return  # остаёмся со старой папкой
        if new.exists() or not old.exists():
            self.backup_dir = str(new)

    _lock = threading.Lock()

    def save(self) -> None:
        data = asdict(self)
        if not self.remember_password:
            data["password"] = ""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        with self._lock:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)  # в файле может храниться пароль
            tmp.replace(SETTINGS_FILE)

    def remember_host(self) -> None:
        entry = f"{self.host}:{self.port}"
        hosts = [h for h in self.recent_hosts if h != entry]
        hosts.insert(0, entry)
        self.recent_hosts = hosts[:8]

    @property
    def backup_path(self) -> Path:
        return Path(self.backup_dir).expanduser()
