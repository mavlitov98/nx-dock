"""Тестовый FTP-сервер, имитирующий DBI на Nintendo Switch.

Запуск (нужен pyftpdlib):
    PYTHONPATH=<путь к pyftpdlib> python3 tests/fake_switch_server.py /tmp/fake_switch 5000

Создаёт структуру как у DBI: «1: SD Card» с atmosphere/contents, JKSV и «Saves».
"""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

CHEATS = """[Infinite Hearts]
04000000 0050C8A0 00000050

{Master Code}
580F0000 00CA2B48

[Moon Jump]
04000000 0010 00000001

[Max Rupees]
04000000 0050D000 0001869F
"""


def tiny_jpeg() -> bytes:
    """Маленькая настоящая JPEG-иконка (через GdkPixbuf)."""
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 32, 32)
    pb.fill(0xFF4B3AFF)
    ok, data = pb.save_to_bufferv("jpeg", [], [])
    return bytes(data)


def make_nro(name: str, author: str, version: str, icon: bytes | None = None,
             body: int = 0x3000) -> bytes:
    """NRO с ассетами: заголовок NRO0, затем ASET (иконка + NACP), как у настоящих .nro."""
    nro = bytearray(os.urandom(body))
    nro[0x10:0x14] = b"NRO0"
    struct.pack_into("<I", nro, 0x18, body)
    icon = icon or b""
    nacp = bytearray(0x4000)
    nacp[0:len(name)] = name.encode()
    nacp[0x200:0x200 + len(author)] = author.encode()
    nacp[0x3060:0x3060 + len(version)] = version.encode()
    aset = bytearray(0x38)
    aset[0:4] = b"ASET"
    struct.pack_into("<QQQQQQ", aset, 8, 0x38, len(icon), 0x38 + len(icon), len(nacp), 0, 0)
    return bytes(nro) + bytes(aset) + icon + bytes(nacp)


# На Windows в имени папки нельзя двоеточие: на диске «1 - SD Card»,
# а клиент по FTP видит «1: SD Card», как у DBI.
ON_DISK = {"1: SD Card": "1 - SD Card", "2: Installed games": "2 - Installed games",
           "4: SD Card install": "4 - SD Card install", "5: SD Card install": "5 - SD Card install",
           "5: NAND install": "5 - NAND install", "7: Saves": "7 - Saves"} \
    if sys.platform == "win32" or os.environ.get("NX_FAKE_WINNAMES") else {}


def disk_name(name: str) -> str:
    return ON_DISK.get(name, name)


def mapped_fs():
    from pyftpdlib.filesystems import AbstractedFS

    to_disk = ON_DISK
    to_ftp = {v: k for k, v in ON_DISK.items()}

    class MappedFS(AbstractedFS):
        def ftp2fs(self, ftppath):
            parts = self.ftpnorm(ftppath).split("/")
            if len(parts) > 1:
                parts[1] = to_disk.get(parts[1], parts[1])
            return super().ftp2fs("/".join(parts))

        def fs2ftp(self, fspath):
            path = super().fs2ftp(fspath)
            parts = path.split("/")
            if len(parts) > 1:
                parts[1] = to_ftp.get(parts[1], parts[1])
            return "/".join(parts)

        def listdir(self, path):
            names = super().listdir(path)
            if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(self.root)):
                names = [to_ftp.get(n, n) for n in names]
            return names

        def format_list(self, basedir, listing, ignore_err=True):
            back = [to_disk.get(n, n) for n in listing] \
                if os.path.normcase(os.path.realpath(basedir)) == os.path.normcase(os.path.realpath(self.root)) \
                else listing
            for line in super().format_list(basedir, back, ignore_err):
                text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
                for disk, ftp in to_ftp.items():
                    if text.rstrip("\r\n").endswith(" " + disk):
                        text = text[: text.rstrip("\r\n").rfind(disk)] + ftp + "\r\n"
                yield text.encode("utf-8") if isinstance(line, bytes) else text

    return MappedFS


def build_tree(root: Path) -> None:
    sd = root / disk_name("1: SD Card")
    contents = sd / "atmosphere" / "contents"
    games = {
        "01007EF00011E000": ["romfs/Actor/Pack/model.sbactorpack", "cheats/ABCDEF0123456789.txt"],
        "0100152000022000": ["romfs/UI/menu.szs", "exefs/main.npdm"],
        "01006A800016E000": ["romfs/fighter/mario/model.nutexb"],
        "0100F2C0115B6000": ["exefs_patches/60fps/patch.ips"],
        "0123456789ABC000": ["romfs/data.bin"],
    }
    for tid, files in games.items():
        for f in files:
            p = contents / tid / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(os.urandom(2048))
    (contents / "01007EF00011E000" / "cheats" / "ABCDEF0123456789.txt").write_text(CHEATS, encoding="utf-8")
    # Отключённый мод (перенесён в contents_disabled).
    off = sd / "atmosphere" / "contents_disabled" / "0100ABF008968000" / "romfs"
    off.mkdir(parents=True, exist_ok=True)
    (off / "pokemon.bin").write_bytes(os.urandom(4096))
    # Homebrew с настоящими заголовками NRO.
    icon = tiny_jpeg()
    (sd / "switch" / "DBI").mkdir(parents=True, exist_ok=True)
    (sd / "switch" / "DBI" / "DBI.nro").write_bytes(make_nro("DBI", "rashevskyv", "800", icon))
    (sd / "switch" / "JKSV.nro").write_bytes(make_nro("JKSV", "J-D-K", "11.05.2024", icon))
    (sd / "switch" / "MyTool").mkdir(exist_ok=True)
    (sd / "switch" / "MyTool" / "mytool.nro").write_bytes(make_nro("My Tool", "me", "0.1"))
    (sd / "switch" / ".overlays").mkdir(exist_ok=True)
    (sd / "switch" / ".overlays" / "ovlmenu.ovl").write_bytes(
        make_nro("Ultrahand", "ppkantorski", "1.0.0", icon))
    # Сборка Ultra NX предыдущей версии.
    aio = sd / "config" / "aio-switch-updater"
    aio.mkdir(parents=True, exist_ok=True)
    (aio / "custom_packs.json").write_text(
        '{"ams": {"[PACK] UltraNX 3.1|R2": "https://example/Ultra.zip"}}', encoding="utf-8")
    (sd / "bootloader").mkdir(exist_ok=True)
    (sd / "bootloader" / "hekate_ipl.ini").write_text("[config]\nautoboot=1  # мои настройки\n", encoding="utf-8")
    (sd / "atmosphere" / "package3").write_bytes(b"OLD-PACKAGE3" * 100)
    (sd / "Nintendo").mkdir(exist_ok=True)
    jksv = sd / "JKSV" / "The Legend of Zelda Breath of the Wild" / "2026-11-30 backup"
    jksv.mkdir(parents=True, exist_ok=True)
    (jksv / "game_data.sav").write_bytes(os.urandom(8192))
    big = sd / "big.bin"
    if not big.exists():
        with open(big, "wb") as fh:
            fh.truncate(64 * 1024 * 1024)  # 64 МБ для проверки прогресса
    saves = root / disk_name("7: Saves")
    s = saves / "01007EF00011E000 [Zelda BotW]" / "0"
    s.mkdir(parents=True, exist_ok=True)
    (s / "option.sav").write_bytes(os.urandom(512))
    (root / disk_name("2: Installed games")).mkdir(exist_ok=True)


def main() -> None:
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    root = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/fake_switch")
    port = int(sys.argv[2] if len(sys.argv) > 2 else 5000)
    throttle = len(sys.argv) > 3 and sys.argv[3] == "slow"
    # «install» — как DBI на порту 6000: пустой корень, загруженные файлы «устанавливаются».
    install_mode = len(sys.argv) > 3 and sys.argv[3] == "install"
    root.mkdir(parents=True, exist_ok=True)
    if not install_mode:
        build_tree(root)

    auth = DummyAuthorizer()
    auth.add_anonymous(str(root), perm="elradfmwMT")
    handler = FTPHandler
    handler.authorizer = auth
    handler.use_sendfile = False
    if ON_DISK:
        handler.abstracted_fs = mapped_fs()
    if throttle:
        from pyftpdlib.handlers import ThrottledDTPHandler
        dtp = ThrottledDTPHandler
        dtp.read_limit = 8 * 1024 * 1024
        dtp.write_limit = 8 * 1024 * 1024
        handler.dtp_handler = dtp
    # DBI не поддерживает MLSD — отключаем, чтобы проверить разбор LIST.
    handler.proto_cmds = {k: v for k, v in handler.proto_cmds.items() if k not in ("MLSD", "MLST")}
    server = FTPServer(("127.0.0.1", port), handler)
    print(f"Fake Switch FTP on 127.0.0.1:{port}, root={root}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
