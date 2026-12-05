"""Поиск консоли с запущенным FTP-сервером DBI в локальной сети.

Перебираются адреса своих подсетей (не больше /24 на интерфейс): быстрая
проверка TCP-порта, затем чтение приветствия FTP (код 220).
"""

from __future__ import annotations

import ipaddress
import json
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

CONNECT_TIMEOUT = 0.6
BANNER_TIMEOUT = 2.0
WORKERS = 128
# Виртуальные интерфейсы, где консоли быть не может.
SKIP_IFACES = ("lo", "docker", "br-", "veth", "virbr", "vmnet", "vboxnet", "tun", "tap", "wg",
               "zt", "tailscale")


@dataclass
class Found:
    host: str
    port: int
    banner: str

    @property
    def is_dbi(self) -> bool:
        return "dbi" in self.banner.lower()


def local_networks() -> list[tuple[str, ipaddress.IPv4Network]]:
    """Собственные IPv4-адреса и их подсети (широкие сети сужаются до /24)."""
    result: list[tuple[str, ipaddress.IPv4Network]] = []
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show", "up"], capture_output=True,
                             text=True, timeout=3, check=True).stdout
        for iface in json.loads(out):
            name = iface.get("ifname", "")
            if name.startswith(SKIP_IFACES):
                continue
            for a in iface.get("addr_info", []):
                if a.get("family") != "inet":
                    continue
                ip = a["local"]
                prefix = max(int(a.get("prefixlen", 24)), 24)
                net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
                if not net.is_loopback and not ipaddress.ip_address(ip).is_link_local:
                    result.append((ip, net))
    except (OSError, ValueError, subprocess.SubprocessError, KeyError):
        pass
    if not result:
        # Запасной способ: адрес, через который идёт трафик наружу (пакеты не отправляются).
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
            if not ip.startswith("127."):
                result.append((ip, ipaddress.ip_network(f"{ip}/24", strict=False)))
        except OSError:
            pass
    return result


def probe(host: str, port: int) -> Found | None:
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT) as s:
            s.settimeout(BANNER_TIMEOUT)
            data = b""
            while b"\n" not in data and len(data) < 512:
                chunk = s.recv(512)
                if not chunk:
                    break
                data += chunk
            try:
                s.sendall(b"QUIT\r\n")
            except OSError:
                pass
    except OSError:
        return None
    banner = data.decode("utf-8", "replace").strip()
    if not banner.startswith("220"):
        return None
    return Found(host, port, banner[3:].strip(" -"))


def scan(ports: list[int], hosts: list[str] | None = None,
         progress: Callable[[int, int], None] | None = None,
         cancel: threading.Event | None = None) -> list[Found]:
    """Найти FTP-серверы. hosts=None — все адреса своих подсетей."""
    if hosts is None:
        nets = local_networks()
        own = {ip for ip, _n in nets}
        seen: set[str] = set()
        hosts = []
        for _ip, net in nets:
            for h in net.hosts():
                s = str(h)
                if s not in own and s not in seen:
                    seen.add(s)
                    hosts.append(s)
    targets = [(h, p) for h in hosts for p in dict.fromkeys(ports)]
    found: list[Found] = []
    done = 0
    lock = threading.Lock()

    def work(target: tuple[str, int]) -> None:
        nonlocal done
        if cancel is not None and cancel.is_set():
            return
        r = probe(*target)
        with lock:
            done += 1
            if r is not None:
                found.append(r)
            if progress:
                progress(done, len(targets))

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(work, targets))
    # DBI — первым, затем по адресу.
    found.sort(key=lambda f: (not f.is_dbi, tuple(int(x) for x in f.host.split("."))))
    return found
