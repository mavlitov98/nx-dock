"""Проверки MtpClient, которых нет у FTP: обрыв кабеля, отмена, устаревший кэш, дубли имён.

    python3 tests/mtp_client_check.py
"""

from __future__ import annotations

import ftplib
import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_switch_server import disk_name  # noqa: E402
from mtp_fake import FakeMtpDevice  # noqa: E402

from nxdock.core.ftp_client import Cancelled, ConnectionConfig, ConnectionLost  # noqa: E402
from nxdock.core.mtp_client import MtpClient  # noqa: E402
from nxdock.core.usb_client import detect_install_root  # noqa: E402

results: list[tuple[str, bool]] = []


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


def raises(fn, exc_type) -> bool:
    try:
        fn()
    except exc_type:
        return True
    except Exception as exc:  # noqa: BLE001
        print("   другое исключение:", type(exc).__name__, exc)
        return False
    return False


root = Path(tempfile.mkdtemp(prefix="nx-mtp-"))
sd = root / disk_name("1: SD Card")  # на Windows в имени папки нельзя двоеточие
(sd / "switch").mkdir(parents=True)
(sd / "switch" / "a.nro").write_bytes(b"A" * 300_000)
(root / disk_name("5: SD Card install")).mkdir()
(root / disk_name("2: Installed games")).mkdir()
work = Path(tempfile.mkdtemp(prefix="nx-mtp-pc-"))

devices: list[FakeMtpDevice] = []


def opener(_id: str) -> FakeMtpDevice:
    d = FakeMtpDevice(root, can_rename=False, chunk=4096)
    devices.append(d)
    return d


c = MtpClient(ConnectionConfig("dev-1", 0), opener)
c.connect()
SD = "/1: SD Card"

check("корень — хранилища", [e.name for e in c.list_dir("/")] ==
      ["1: SD Card", "2: Installed games", "5: SD Card install"])
check("папка установки DBI", detect_install_root(c) == "/5: SD Card install")
check("нет устройства — понятная ошибка",
      raises(lambda: MtpClient(ConnectionConfig("", 0), opener).connect(), ConnectionLost))

# Загрузка поверх существующего файла: MTP допускает дубли имён — старый удаляется.
src = work / "b.bin"
src.write_bytes(os.urandom(50_000))
c.upload_file(str(src), f"{SD}/switch/a.nro")
names = [e.name for e in c.list_dir(f"{SD}/switch")]
check("перезапись без дубля", names == ["a.nro"] and (sd / "switch/a.nro").read_bytes()
      == src.read_bytes(), str(names))

# Отмена загрузки: файл не появляется, прогресс был.
cancel = threading.Event()
seen = []


def prog(n: int) -> None:
    seen.append(n)
    if sum(seen) > 10_000:
        cancel.set()


big = work / "big.bin"
big.write_bytes(os.urandom(200_000))
check("отмена загрузки", raises(lambda: c.upload_file(str(big), f"{SD}/big.bin", prog, cancel),
                                Cancelled) and not (sd / "big.bin").exists())

# Отмена скачивания.
cancel2 = threading.Event()
got = []


def prog2(n: int) -> None:
    got.append(n)
    cancel2.set()


check("отмена скачивания", raises(lambda: c.download_file(
    f"{SD}/switch/a.nro", str(work / "dl.bin"), prog2, cancel2), Cancelled))

# Докачки нет: resume начинает заново и откатывает прогресс.
part = work / "part.bin"
part.write_bytes(b"x" * 1000)
deltas = []
c.download_file(f"{SD}/switch/a.nro", str(part), deltas.append, resume=True)
check("докачка → заново", deltas[0] == -1000 and part.read_bytes() == src.read_bytes())

# Фрагмент и «слишком большой файл».
check("фрагмент файла", c.read_range(f"{SD}/switch/a.nro", 100, 50) == src.read_bytes()[100:150])
check("read_bytes с лимитом", raises(lambda: c.read_bytes(f"{SD}/switch/a.nro", limit=1000),
                                     Exception))

# Файл изменили на консоли мимо программы: кэш устарел — повтор с чистым кэшем.
c.list_dir(f"{SD}/switch")
(sd / "switch" / "a.nro").unlink()
(sd / "switch" / "a.nro").write_bytes(b"NEW")
check("устаревший кэш", c.read_bytes(f"{SD}/switch/a.nro") == b"NEW")

# Нет файла → 550, как у FTP.
check("нет файла → 550", raises(lambda: c.read_bytes(f"{SD}/nope.txt"), ftplib.error_perm))
check("папка в корне → 550", raises(lambda: c.mkdir("/Новая"), ftplib.error_perm))

# Переименование без поддержки устройства — через ПК.
c.rename(f"{SD}/switch/a.nro", f"{SD}/switch/b.nro")
check("переименование через ПК", (sd / "switch/b.nro").read_bytes() == b"NEW"
      and not (sd / "switch/a.nro").exists())
c.makedirs(f"{SD}/x/y/z")
c.write_bytes(f"{SD}/x/y/z/f.txt", "привет".encode())
c.rename(f"{SD}/x", f"{SD}/x2")
check("перенос папки через ПК", (sd / "x2/y/z/f.txt").read_text(encoding="utf-8") == "привет"
      and not (sd / "x").exists())

# Обрыв кабеля посреди передачи → ConnectionLost, переподключение открывает устройство заново.
devices[-1].gone = True
check("обрыв → ConnectionLost", raises(lambda: c.list_dir(SD), ConnectionLost)
      and not c.connected)
before = len(devices)
check("переподключение", [e.name for e in c.list_dir(SD)] == ["switch", "x2"]
      and len(devices) == before + 1)
c.noop()

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} проверок пройдено", flush=True)
sys.exit(1 if failed else 0)
