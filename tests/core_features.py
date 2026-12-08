"""Проверка новых функций ядра на тестовом FTP-сервере (без интерфейса).

    PYTHONPATH=<pyftpdlib> python3 tests/fake_switch_server.py /tmp/fake 2131 &
    NX_PORT=2131 NX_FTP_ROOT=/tmp/fake python3 tests/core_features.py

Ultra NX проверяется на локальном «релизе» (file://), без обращения к GitHub.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("XDG_CACHE_HOME", tempfile.mkdtemp(prefix="nxd-cache-"))

from gi.repository import GLib  # noqa: E402

from nxdock.core import cheats, discovery, homebrew, sd_backup, space, ultranx  # noqa: E402
from nxdock.core.ftp_client import ConnectionConfig, FtpClient  # noqa: E402
from nxdock.core.github import Asset, Release  # noqa: E402
from nxdock.core.mods import (CONTENTS_REL, DISABLED_REL, analyze_package,  # noqa
                              find_conflicts, list_mod_titles, package_files, set_mod_enabled)
from nxdock.core.paths import rjoin  # noqa: E402
from nxdock.core.transfers import Direction, JobStatus, TransferManager  # noqa: E402

PORT = int(os.environ.get("NX_PORT", "2131"))
FTP_ROOT = Path(os.environ["NX_FTP_ROOT"])
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_switch_server import disk_name  # noqa: E402

SD_DISK = FTP_ROOT / disk_name("1: SD Card")
SD = "/1: SD Card"
results: list[tuple[str, bool]] = []


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


# NX_CLIENT=mtp — те же проверки через MtpClient (как USB на Windows) на фальшивом
# MTP-устройстве поверх папки тестового сервера; NX_MTP_RENAME=0 — устройство
# не умеет переименовывать (перенос через ПК).
USE_MTP = os.environ.get("NX_CLIENT") == "mtp"


def new_client() -> FtpClient:
    if USE_MTP:
        from mtp_fake import FakeMtpDevice
        from nxdock.core.mtp_client import MtpClient
        rename = os.environ.get("NX_MTP_RENAME", "1") != "0"
        return MtpClient(ConnectionConfig("fake-device", 0),  # type: ignore[return-value]
                         lambda _id: FakeMtpDevice(FTP_ROOT, can_rename=rename))
    return FtpClient(ConnectionConfig("127.0.0.1", PORT))


def client() -> FtpClient:
    c = new_client()
    c.connect()
    return c


def run_job(tm: TransferManager, make) -> object:
    loop = GLib.MainLoop()
    box = {}

    def done(job):
        box["job"] = job
        loop.quit()

    make(done)
    GLib.timeout_add_seconds(120, loop.quit)
    loop.run()
    return box.get("job")


c = client()
tm = TransferManager(new_client)

# ------------------------------------------------------------ чтение фрагментов
data = (SD_DISK / "switch/DBI/DBI.nro").read_bytes()
part = c.read_range(f"{SD}/switch/DBI/DBI.nro", 0x10, 16)
check("read_range: фрагмент из середины", part == data[0x10:0x20])
part = c.read_range(f"{SD}/switch/DBI/DBI.nro", len(data) - 100, 4096)
check("read_range: хвост файла короче запроса", part == data[-100:])
check("соединение живо после обрыва передачи", c.list_dir(SD) and True)
c.write_bytes(f"{SD}/test.txt", "привет".encode())
check("write_bytes/read_bytes", c.read_bytes(f"{SD}/test.txt").decode() == "привет")
c.delete_file(f"{SD}/test.txt")

# ------------------------------------------------------------ homebrew
apps = homebrew.list_homebrew(c, SD)
names = {a.filename: a for a in apps}
check("homebrew: найдены .nro и .ovl",
      {"DBI.nro", "JKSV.nro", "mytool.nro", "ovlmenu.ovl"} <= set(names), str(list(names)))
for a in apps:
    a.info = homebrew.load_info(c, a)
dbi = names["DBI.nro"]
check("homebrew: NACP прочитан", (dbi.info.name, dbi.info.author, dbi.info.version)
      == ("DBI", "rashevskyv", "800"), str(dbi.info))
check("homebrew: иконка JPEG сохранена", dbi.info.icon and Path(dbi.info.icon).read_bytes()[:2]
      == b"\xff\xd8")
check("homebrew: кэш метаданных", homebrew.cached_info(dbi.path, dbi.size) is not None)
check("homebrew: каталог сопоставлен",
      homebrew.match_catalog(dbi).repo == "rashevskyv/dbi"
      and homebrew.match_catalog(names["ovlmenu.ovl"]).repo == "ppkantorski/Ultrahand-Overlay"
      and homebrew.match_catalog(names["mytool.nro"]) is None)

# Обновление приложения: бэкап старого файла и загрузка нового (через планировщик).
new_nro = Path(tempfile.mkdtemp()) / "DBI.nro"
sys.path.insert(0, str(Path(__file__).parent))
from fake_switch_server import make_nro  # noqa: E402
new_nro.write_bytes(make_nro("DBI", "rashevskyv", "912", None))
check("homebrew: проверка формата NRO", homebrew.extract_update(homebrew.CATALOG[0], new_nro)
      == new_nro)

# ------------------------------------------------------------ моды
contents = rjoin(SD, CONTENTS_REL)
disabled = rjoin(SD, DISABLED_REL)
titles = {t.title_id: t for t in list_mod_titles(c, contents, lambda t: None, disabled)}
poke = titles.get("0100ABF008968000")
check("моды: отключённый мод в списке", poke is not None and not poke.enabled
      and poke.disabled_parts == ["romfs"])
zelda = titles["01007EF00011E000"]
check("моды: читы не считаются частью мода", zelda.mod_parts == ["romfs"])
set_mod_enabled(c, zelda, False)
check("моды: отключение переносит romfs, читы остаются",
      (SD_DISK / DISABLED_REL / "01007EF00011E000/romfs").is_dir()
      and not (SD_DISK / CONTENTS_REL / "01007EF00011E000/romfs").exists()
      and (SD_DISK / CONTENTS_REL / "01007EF00011E000/cheats").is_dir())
titles = {t.title_id: t for t in list_mod_titles(c, contents, lambda t: None, disabled)}
set_mod_enabled(c, titles["01007EF00011E000"], True)
check("моды: включение возвращает файлы",
      (SD_DISK / CONTENTS_REL / "01007EF00011E000/romfs").is_dir()
      and not (SD_DISK / DISABLED_REL / "01007EF00011E000").exists())
# Конфликт: и включённый, и отключённый romfs.
(SD_DISK / DISABLED_REL / "01007EF00011E000/romfs").mkdir(parents=True)
titles = {t.title_id: t for t in list_mod_titles(c, contents, lambda t: None, disabled)}
try:
    set_mod_enabled(c, titles["01007EF00011E000"], True)
    check("моды: конфликт при включении обнаружен", False)
except Exception as exc:  # noqa: BLE001
    check("моды: конфликт при включении обнаружен", "romfs" in str(exc), str(exc))
shutil.rmtree(SD_DISK / DISABLED_REL / "01007EF00011E000")

pkg_dir = Path(tempfile.mkdtemp()) / "mod"
(pkg_dir / "romfs/Actor/Pack").mkdir(parents=True)
(pkg_dir / "romfs/Actor/Pack/model.sbactorpack").write_bytes(b"x")
(pkg_dir / "romfs/new.bin").write_bytes(b"y")
pkg = analyze_package(str(pkg_dir))
files = package_files(pkg, "01007EF00011E000")
conf = find_conflicts(c, contents, files)
check("моды: конфликт файлов при установке",
      conf == {"01007EF00011E000": ["romfs/Actor/Pack/model.sbactorpack"]}, str(conf))

# ------------------------------------------------------------ читы
raw = c.read_bytes(f"{contents}/01007EF00011E000/cheats/ABCDEF0123456789.txt")
cs = cheats.parse_cheats(cheats.decode(raw))
check("читы: разбор файла", [(x.name, x.master) for x in cs] ==
      [("Infinite Hearts", False), ("Master Code", True), ("Moon Jump", False),
       ("Max Rupees", False)])
c.write_bytes(f"{contents}/01007EF00011E000/cheats/toggles.txt",
              cheats.render_toggles({"Moon Jump": False, "Infinite Hearts": True}).encode())
check("читы: toggles.txt записан", cheats.parse_toggles(
    (SD_DISK / CONTENTS_REL / "01007EF00011E000/cheats/toggles.txt").read_text(encoding="utf-8"))
      == {"Moon Jump": False, "Infinite Hearts": True})

# ------------------------------------------------------------ бэкап SD (инкрементальный)
base = Path(tempfile.mkdtemp(prefix="nxd-bk-"))
folders = ["atmosphere", "switch", "config", "bootloader"]


def backup(done):
    plan, finish = sd_backup.make_planner(base, SD, folders)
    tm.custom(Direction.DOWNLOAD, "Бэкап SD", str(base), plan, finish, done)


job1 = run_job(tm, backup)
snaps = sd_backup.list_snapshots(base)
check("бэкап SD: первая копия", job1.status == JobStatus.DONE and len(snaps) == 1
      and job1.result["downloaded"] > 0, f"{job1.status} {job1.error} {job1.result.get('downloaded')}")
check("бэкап SD: файлы совпадают", (snaps[0].files_dir / "switch/DBI/DBI.nro").read_bytes()
      == (SD_DISK / "switch/DBI/DBI.nro").read_bytes())
# Меняем один большой файл (≥ 64 КБ без даты пересчитывался бы по размеру) и один маленький.
(SD_DISK / "switch/JKSV.nro").write_bytes(make_nro("JKSV", "J-D-K", "12.02.2025", None,
                                                   body=0x20000))
GLib.usleep(1_100_000)
job2 = run_job(tm, backup)
snaps = sd_backup.list_snapshots(base)
r = job2.result
check("бэкап SD: вторая копия инкрементальная", job2.status == JobStatus.DONE and len(snaps) == 2
      and r["linked"] > 0 and r["downloaded"] < job1.result["downloaded"],
      f"скачано {r['downloaded']}, связано {r['linked']}")
check("бэкап SD: изменённый файл обновлён", (snaps[0].files_dir / "switch/JKSV.nro").read_bytes()
      == (SD_DISK / "switch/JKSV.nro").read_bytes())
same = snaps[0].files_dir / "atmosphere/package3"
check("бэкап SD: неизменный файл — жёсткая ссылка", same.stat().st_nlink >= 2)
sd_backup.delete_snapshot(snaps[1])
check("бэкап SD: удаление старой копии не трогает новую", same.read_bytes()[:12] ==
      b"OLD-PACKAGE3")

# На Windows chmod не запрещает чтение — этот случай проверяется только на Linux.
if sys.platform != "win32":
    # Atmosphère не отдаёт свои ключи (automatic_backups) — копия пропускает их, а не падает.
    locked = SD_DISK / "atmosphere/automatic_backups/XXX_PRODINFO.bin"
    locked.parent.mkdir(parents=True, exist_ok=True)
    locked.write_bytes(b"\0" * 64)
    locked.chmod(0)

    def backup_skip(done):
        plan, finish = sd_backup.make_planner(base, SD, folders)
        tm.custom(Direction.DOWNLOAD, "Бэкап SD", str(base), plan, finish, done,
                  skip_unreadable=True)

    GLib.usleep(1_100_000)  # имя копии — с точностью до секунды
    job3 = run_job(tm, backup_skip)
    locked.chmod(0o644)
    rel = "atmosphere/automatic_backups/XXX_PRODINFO.bin"
    check("бэкап SD: недоступный файл пропущен, копия создана",
          job3.status == JobStatus.DONE and [p.endswith("XXX_PRODINFO.bin") for p in job3.skipped] == [True]
          and rel not in sd_backup.list_snapshots(base)[0].files,
          f"{job3.status} {job3.error} {job3.skipped}")
    locked.unlink()
    sd_backup.delete_snapshot(sd_backup.list_snapshots(base)[0])

# ------------------------------------------------------------ Ultra NX
check("Ultra NX: установленная версия", ultranx.installed_version(c, SD) == "3.1|R2")
check("Ultra NX: версия из имени релиза", ultranx.release_version(
    Release("x", "3.1-R3", "UltraNX 3.1|R3", "", "", "", [])) == "3.1|R3")
check("Ultra NX: сравнение версий", ultranx.same_version("3.1|R3", "3.1-R3")
      and not ultranx.same_version("3.1|R2", "3.1|R3"))

rel_dir = Path(tempfile.mkdtemp(prefix="nxd-rel-"))
zpath = rel_dir / "Ultra.zip"
with zipfile.ZipFile(zpath, "w") as z:
    z.writestr("atmosphere/package3", b"NEW-PACKAGE3")
    z.writestr("atmosphere/contents/0100000000001000/exefs.nsp", b"sysmodule")
    z.writestr("bootloader/hekate_ipl.ini", "[config]\nautoboot=0\n")
    z.writestr("config/aio-switch-updater/custom_packs.json",
               '{"ams": {"[PACK] UltraNX 3.1|R3": "x"}}')
    z.writestr("config/aio-switch-updater/preserve.txt", "/bootloader/hekate_ipl.ini\n")
    z.writestr("SaltySD/plugins/Game/plugin.elf", b"elf")
    z.writestr("switch/NewApp/new.nro", make_nro("New", "a", "1"))
digest = hashlib.sha256(zpath.read_bytes()).hexdigest()
release = Release("Ultra-NX/UltraNX", "3.1-R3", "UltraNX 3.1|R3", "", "### RU:\n- [Обновлено] "
                  "[Atmosphère 1.12.2](https://x)\n### EN:\n- Updated", "",
                  [Asset("Ultra.zip", zpath.as_uri(), zpath.stat().st_size, digest)])
check("Ultra NX: описание релиза", ultranx.release_notes(release) == "- [Обновлено] Atmosphère 1.12.2",
      repr(ultranx.release_notes(release)))
bad = Release("x", "t", "UltraNX 3.1|R3", "", "", "",
              [Asset("Ultra.zip", zpath.as_uri(), zpath.stat().st_size, "0" * 64)])
try:
    ultranx.prepare(bad, lambda *_a: None)
    check("Ultra NX: неверная SHA-256 отклонена", False)
except Exception as exc:  # noqa: BLE001
    check("Ultra NX: неверная SHA-256 отклонена", "Контрольная сумма" in str(exc), str(exc))

pkgu = ultranx.prepare(release, lambda *_a: None)
check("Ultra NX: архив подготовлен", pkgu.version == "3.1|R3" and len(pkgu.files) == 7
      and "bootloader/hekate_ipl.ini" in pkgu.preserve, str(pkgu.files))
before = {p: p.read_bytes() for p in SD_DISK.rglob("*") if p.is_file() and p.name != "big.bin"}
ubase = Path(tempfile.mkdtemp(prefix="nxd-unx-"))


def unx_backup(done):
    plan, finish = ultranx.backup_planner(pkgu, SD, ubase, True, "3.1|R2")
    tm.custom(Direction.DOWNLOAD, "Ultra NX · бэкап", str(ubase), plan, finish, done)


bjob = run_job(tm, unx_backup)
check("Ultra NX: резервная копия", bjob.status == JobStatus.DONE
      and sorted(bjob.result["replaced"]) == ["atmosphere/package3",
                                              "config/aio-switch-updater/custom_packs.json"]
      and bjob.result["kept"] == ["bootloader/hekate_ipl.ini"]
      and "switch/NewApp" in bjob.result["added_dirs"], json.dumps(bjob.result.get("replaced")))


def unx_install(done):
    plan, finish = ultranx.install_planner(pkgu, SD, bjob)
    tm.custom(Direction.UPLOAD, "Ultra NX · установка", SD, plan, finish, done)


ijob = run_job(tm, unx_install)
check("Ultra NX: установка", ijob.status == JobStatus.DONE
      and (SD_DISK / "atmosphere/package3").read_bytes() == b"NEW-PACKAGE3"
      and (SD_DISK / "switch/NewApp/new.nro").exists(), ijob.error)
check("Ultra NX: настройки пользователя сохранены",
      "мои настройки" in (SD_DISK / "bootloader/hekate_ipl.ini").read_text(encoding="utf-8"))
check("Ultra NX: новая версия определяется", ultranx.installed_version(c, SD) == "3.1|R3")
backups = ultranx.list_backups(ubase)
check("Ultra NX: копия в списке со статусом", len(backups) == 1
      and backups[0].status == "installed")


def unx_rollback(done):
    plan, finish = ultranx.rollback_planner(backups[0], SD)
    tm.custom(Direction.UPLOAD, "Ultra NX · откат", SD, plan, finish, done)


rjob = run_job(tm, unx_rollback)
after = {p: p.read_bytes() for p in SD_DISK.rglob("*") if p.is_file() and p.name != "big.bin"}
check("Ultra NX: откат вернул SD в исходное состояние", rjob.status == JobStatus.DONE
      and after == before and not (SD_DISK / "switch/NewApp").exists()
      and not (SD_DISK / "SaltySD").exists(),
      f"{rjob.error} лишние: {[str(p) for p in set(after) - set(before)]} "
      f"изменены: {[str(p) for p in before if after.get(p) != before[p]]}")
check("Ultra NX: версия после отката", ultranx.installed_version(c, SD) == "3.1|R2")

# ------------------------------------------------------------ место на SD
tree = space.scan(c, SD)
total = sum(p.stat().st_size for p in SD_DISK.rglob("*") if p.is_file())
check("место: сумма размеров", tree.size == total, f"{tree.size} vs {total}")
cats = {x.key: x.size for x in space.categories(tree)}
check("место: категории", cats.get("homebrew", 0) > 0 and cats.get("mods", 0) > 0
      and sum(cats.values()) == total, str(cats))
check("место: крупнейший файл", space.largest_files(tree, 1)[0].name == "big.bin")

# ------------------------------------------------------------ поиск в сети
found = discovery.scan([PORT], hosts=["127.0.0.1", "127.0.0.2"])
check("поиск: FTP найден по приветствию", [f.host for f in found] == ["127.0.0.1"], str(found))

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} проверок пройдено", flush=True)
sys.exit(1 if failed else 0)
