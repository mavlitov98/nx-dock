"""MTP на Windows: Windows Portable Devices (WPD) через COM (comtypes).

Тот же системный интерфейс, через который Проводник показывает консоль. Все объекты
COM живут в одном отдельном потоке (_ComThread): так их можно вызывать из любых
рабочих потоков программы, а главный поток GTK остаётся в своём режиме COM
(он нужен Windows для перетаскивания файлов).

Простые методы вызываются через библиотеку типов WPD. Методы с массивами и потоками
(GetDevices, Next, Read/Write, GetStream, Delete…) в библиотеке типов описаны так,
что comtypes передаёт их неверно, — они вызываются напрямую по таблице методов
(_vcall); номер метода берётся из библиотеки типов.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import struct
import sys
import threading
from ctypes import POINTER, byref, c_long, c_ulong, c_ulonglong, c_void_p, c_wchar_p
from datetime import datetime, timedelta
from typing import Callable

from .mtp_client import (MtpDenied, MtpError, MtpExists, MtpGone, MtpNoSpace, MtpNotFound,
                         MtpObject, MtpUnsupported)

log = logging.getLogger(__name__)
log.setLevel(logging.INFO)  # события USB попадают в журнал nxdock.log

CLIENT_NAME = "NX Dock"
READ_CHUNK = 256 * 1024
DEVICE_OBJECT_ID = "DEVICE"

# GUID и номера свойств — из PortableDevice.h (Windows SDK).
_OBJECT_PROPS = "{EF6B490D-5CD8-437A-AFFC-DA8B60EE4A3C}"
_CLIENT_INFO = "{204D9F0C-2292-4080-9F42-40664E70F859}"
_RESOURCE_PROPS = "{E81E79BE-34F0-41BF-B53F-F1A06AE87842}"
PK_PARENT_ID = (_OBJECT_PROPS, 3)
PK_NAME = (_OBJECT_PROPS, 4)
PK_FORMAT = (_OBJECT_PROPS, 6)
PK_CONTENT_TYPE = (_OBJECT_PROPS, 7)
PK_SIZE = (_OBJECT_PROPS, 11)
PK_ORIGINAL_FILE_NAME = (_OBJECT_PROPS, 12)
PK_DATE_MODIFIED = (_OBJECT_PROPS, 19)
PK_CLIENT_NAME = (_CLIENT_INFO, 2)
PK_CLIENT_MAJOR = (_CLIENT_INFO, 3)
PK_CLIENT_MINOR = (_CLIENT_INFO, 4)
PK_CLIENT_REVISION = (_CLIENT_INFO, 5)
PK_RESOURCE_DEFAULT = (_RESOURCE_PROPS, 0)

CT_FOLDER = "{27E2E392-A111-48E0-AB0C-E17705A05F85}"
CT_FUNCTIONAL_OBJECT = "{99ED0160-17FF-4C44-9D98-1D7A6F941921}"
CT_GENERIC_FILE = "{0085E0A6-8D34-45D7-BC5C-447E59C73D48}"
FMT_PROPERTIES_ONLY = "{30010000-AE6C-4804-98BA-C57B46965FE7}"
FMT_UNSPECIFIED = "{30000000-AE6C-4804-98BA-C57B46965FE7}"

STGM_READ = 0
STGC_DEFAULT = 0
VT_DATE = 7
VT_LPWSTR = 31
DELETE_NO_RECURSION = 0
DELETE_WITH_RECURSION = 1

# HRESULT → тип ошибки.
_NOT_FOUND = {0x80070002, 0x80070003, 0x80070490, 0x8007007B}
_EXISTS = {0x80070050, 0x800700B7}
_DENIED = {0x80070005, 0x80070020, 0x80070021, 0x80070013}
_UNSUPPORTED = {0x80004001, 0x80070032, 0x800700AA}
_NO_SPACE = {0x80070070, 0x80070027}
_ABORT = {0x80004004, 0x800704C7}


class _HResult(Exception):
    def __init__(self, hr: int, where: str):
        super().__init__(f"{where}: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        self.hr = hr & 0xFFFFFFFF


def _mtp_error(exc: BaseException, where: str) -> MtpError:
    hr = getattr(exc, "hr", None)
    if hr is None:
        hr = getattr(exc, "hresult", None)
    if hr is None and getattr(exc, "args", None) and isinstance(exc.args[0], int):
        hr = exc.args[0]  # comtypes.COMError(hresult, text, details)
    hr = (hr or 0) & 0xFFFFFFFF
    text = f"{where} (0x{hr:08X})"
    if hr in _NOT_FOUND:
        return MtpNotFound(text, hr)
    if hr in _EXISTS:
        return MtpExists(text, hr)
    if hr in _DENIED:
        return MtpDenied(text, hr)
    if hr in _UNSUPPORTED:
        return MtpUnsupported(text, hr)
    if hr in _NO_SPACE:
        return MtpNoSpace(text, hr)
    return MtpGone(text, hr)  # отключение кабеля, DBI закрыт, таймауты


# ---------------------------------------------------------------- поток COM

class _ComThread:
    """Один поток для всех вызовов COM (MTA)."""

    def __init__(self) -> None:
        self._jobs: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self.api = None

    def call(self, fn: Callable, *args):
        if threading.current_thread() is self._thread:
            return fn(*args)
        with self._start_lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="wpd-com", daemon=True)
                self._thread.start()
        done = threading.Event()
        box: dict = {}
        self._jobs.put((fn, args, box, done))
        done.wait()
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _loop(self) -> None:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED — до импорта comtypes
        try:
            self.api = _Api()
        except BaseException as exc:  # noqa: BLE001
            log.exception("WPD недоступен")
            self.api = exc
        while True:
            fn, args, box, done = self._jobs.get()
            try:
                if isinstance(self.api, BaseException):
                    raise MtpGone(f"Windows Portable Devices недоступен: {self.api}")
                box["result"] = fn(*args)
            except BaseException as exc:  # noqa: BLE001 - передаём в вызывающий поток
                box["error"] = exc
            finally:
                done.set()


_COM = _ComThread()


# ---------------------------------------------------------------- обёртка над COM

def _vcall(obj, iface, name: str, fallback: int, argtypes: tuple, *args) -> int:
    """Вызвать метод COM по таблице методов. Номер — по библиотеке типов (или fallback)."""
    slot = method_slot(iface, name)
    index = fallback if slot is None else slot
    ptr = obj if isinstance(obj, int) else ctypes.cast(obj, c_void_p).value
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(c_long, c_void_p, *argtypes)  # type: ignore[attr-defined]
    hr = proto(vtbl[index])(ptr, *args)
    if hr < 0:
        raise _HResult(hr, f"{iface.__name__}.{name}")
    return hr


def _release(ptr: int) -> None:
    if ptr:
        vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
        ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vtbl[2])(ptr)  # type: ignore[attr-defined]


def _take_wstr(ptr: int) -> str:
    """Строка, выделенная устройством (CoTaskMemAlloc): прочитать и освободить."""
    if not ptr:
        return ""
    try:
        return ctypes.wstring_at(ptr)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(c_void_p(ptr))  # type: ignore[attr-defined]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("value", ctypes.c_byte * 16)]


def _ole_date(days: float) -> datetime | None:
    try:
        return datetime(1899, 12, 30) + timedelta(days=days) if days > 0 else None
    except (OverflowError, ValueError):
        return None


class _Api:
    """Библиотеки типов WPD и фабрики объектов (создаётся в потоке COM)."""

    def __init__(self) -> None:
        import comtypes
        import comtypes.client as cc

        try:
            comtypes.CoInitializeEx(getattr(comtypes, "COINIT_MULTITHREADED", 0))
        except Exception:  # noqa: BLE001 - уже инициализирован при импорте comtypes
            pass
        self.comtypes = comtypes
        self.cc = cc
        self.port = cc.GetModule("portabledeviceapi.dll")
        self.types = cc.GetModule("portabledevicetypes.dll")

    def create(self, coclass, iface):
        return self.cc.CreateObject(coclass, clsctx=self.comtypes.CLSCTX_INPROC_SERVER,
                                    interface=iface)

    def key(self, spec: tuple[str, int]):
        # Тип ключа — из библиотеки PortableDeviceTypes: её методы (IPortableDeviceValues,
        # коллекции ключей) проверяют тип строго.
        cls = getattr(self.types, "_tagpropertykey", None) or getattr(self.port, "_tagpropertykey")
        k = cls()
        k.fmtid = self.comtypes.GUID(spec[0])
        k.pid = spec[1]
        return k

    def guid(self, text: str):
        return self.comtypes.GUID(text)

    def values(self):
        return self.create(self.types.PortableDeviceValues, self.types.IPortableDeviceValues)

    def keys(self, *specs: tuple[str, int]):
        kc = self.create(self.types.PortableDeviceKeyCollection,
                         self.types.IPortableDeviceKeyCollection)
        for spec in specs:
            kc.Add(self.key(spec))
        return kc

    # ---- список устройств
    def list_devices(self) -> list[tuple[str, str, str]]:
        port = self.port
        mgr = self.create(port.PortableDeviceManager, port.IPortableDeviceManager)
        iface = port.IPortableDeviceManager
        try:
            _vcall(mgr, iface, "RefreshDeviceList", 4, ())
        except _HResult:
            pass
        count = c_ulong(0)
        _vcall(mgr, iface, "GetDevices", 3, (c_void_p, POINTER(c_ulong)), None, byref(count))
        if not count.value:
            return []
        arr = (c_void_p * count.value)()
        _vcall(mgr, iface, "GetDevices", 3, (c_void_p, POINTER(c_ulong)),
               ctypes.cast(arr, c_void_p), byref(count))
        ids = [_take_wstr(arr[i]) for i in range(count.value)]

        def text(method: str, slot: int, dev_id: str) -> str:
            size = c_ulong(0)
            args = (c_wchar_p, c_void_p, POINTER(c_ulong))
            try:
                _vcall(mgr, iface, method, slot, args, dev_id, None, byref(size))
                if not size.value:
                    return ""
                buf = ctypes.create_unicode_buffer(size.value + 1)
                _vcall(mgr, iface, method, slot, args, dev_id, ctypes.cast(buf, c_void_p),
                       byref(size))
                return buf.value
            except _HResult:
                return ""

        result = []
        for dev_id in ids:
            name = text("GetDeviceFriendlyName", 5, dev_id)
            maker = text("GetDeviceManufacturer", 7, dev_id)
            desc = text("GetDeviceDescription", 6, dev_id)
            log.info("WPD: устройство %r (%s; %s) %s", name, maker, desc, dev_id)
            result.append((dev_id, name or desc or "MTP-устройство", maker))
        return result


# ---------------------------------------------------------------- устройство

class WpdDevice:
    """Открытое MTP-устройство. Все методы выполняются в потоке COM."""

    root_id = DEVICE_OBJECT_ID

    def __init__(self, device_id: str, name: str = ""):
        self.device_id = device_id
        self.name = name
        self._dev = None
        self._content = None
        self._props = None
        self._resources = None
        self._keys = None
        _COM.call(self._open)

    def _api(self) -> _Api:
        return _COM.api  # type: ignore[return-value]

    def _run(self, where: str, fn: Callable, *args):
        def guarded():
            try:
                return fn(*args)
            except MtpError:
                raise
            except Exception as exc:  # noqa: BLE001 - COMError, _HResult, OSError
                err = _mtp_error(exc, where)
                log.warning("WPD: %s → %s: %s", where, type(err).__name__, exc)
                raise err from exc
        return _COM.call(guarded)

    # ---- открытие
    def _open(self) -> None:
        try:
            api = self._api()
            info = api.values()
            info.SetStringValue(api.key(PK_CLIENT_NAME), CLIENT_NAME)
            info.SetUnsignedIntegerValue(api.key(PK_CLIENT_MAJOR), 1)
            info.SetUnsignedIntegerValue(api.key(PK_CLIENT_MINOR), 0)
            info.SetUnsignedIntegerValue(api.key(PK_CLIENT_REVISION), 0)
            dev = api.create(api.port.PortableDevice, api.port.IPortableDevice)
            dev.Open(self.device_id, info)
            self._dev = dev
            self._content = dev.Content()
            self._props = self._content.Properties()
            self._resources = self._content.Transfer()
            self._keys = api.keys(PK_NAME, PK_ORIGINAL_FILE_NAME, PK_CONTENT_TYPE, PK_FORMAT,
                                  PK_SIZE, PK_DATE_MODIFIED)
            log.info("WPD: открыто %s", self.name or self.device_id)
        except MtpError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _mtp_error(exc, "Открытие устройства") from exc

    def close(self) -> None:
        def op() -> None:
            if self._dev is not None:
                try:
                    self._dev.Close()
                except Exception:  # noqa: BLE001
                    pass
            self._dev = self._content = self._props = self._resources = None
        _COM.call(op)

    # ---- чтение свойств
    def _object(self, obj_id: str) -> MtpObject:
        api = self._api()
        vals = self._props.GetValues(obj_id, self._keys)

        def string(spec) -> str:
            try:
                return vals.GetStringValue(api.key(spec)) or ""
            except Exception:  # noqa: BLE001 - свойства нет
                return ""

        name = string(PK_ORIGINAL_FILE_NAME) or string(PK_NAME) or obj_id
        is_dir = False
        for spec, folders in ((PK_CONTENT_TYPE, (CT_FOLDER, CT_FUNCTIONAL_OBJECT)),
                              (PK_FORMAT, (FMT_PROPERTIES_ONLY,))):
            try:
                g = str(vals.GetGuidValue(api.key(spec))).upper()
                if any(g == f.upper() for f in folders):
                    is_dir = True
                    break
            except Exception:  # noqa: BLE001
                pass
        size = 0
        if not is_dir:
            try:
                size = int(vals.GetUnsignedLargeIntegerValue(api.key(PK_SIZE)))
            except Exception:  # noqa: BLE001
                size = 0
        return MtpObject(obj_id, name, is_dir, size, self._date(vals))

    def _date(self, vals) -> datetime | None:
        """Дата изменения (VT_DATE). Не критична: бэкап без неё сравнивает размеры."""
        try:
            pv = _PropVariant()
            api = self._api()
            _vcall(vals, api.types.IPortableDeviceValues, "GetValue", 6,
                   (c_void_p, c_void_p), byref(api.key(PK_DATE_MODIFIED)), byref(pv))
            if pv.vt == VT_DATE:
                return _ole_date(struct.unpack_from("<d", bytes(pv.value))[0])
            ctypes.windll.ole32.PropVariantClear(byref(pv))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        return None

    def _child_ids(self, parent_id: str) -> list[str]:
        api = self._api()
        enum = self._content.EnumObjects(0, parent_id, None)
        iface = api.port.IEnumPortableDeviceObjectIDs
        ids: list[str] = []
        while True:
            arr = (c_void_p * 64)()
            fetched = c_ulong(0)
            hr = _vcall(enum, iface, "Next", 3, (c_ulong, c_void_p, POINTER(c_ulong)),
                        64, ctypes.cast(arr, c_void_p), byref(fetched))
            ids.extend(_take_wstr(arr[i]) for i in range(fetched.value))
            if hr == 1 or fetched.value == 0:  # S_FALSE — больше нет
                break
        return ids

    def children(self, obj_id: str) -> list[MtpObject]:
        def op() -> list[MtpObject]:
            return [self._object(i) for i in self._child_ids(obj_id)]
        return self._run("Список папки", op)

    # ---- изменение
    def _new_values(self, parent_id: str, name: str):
        api = self._api()
        vals = api.values()
        vals.SetStringValue(api.key(PK_PARENT_ID), parent_id)
        vals.SetStringValue(api.key(PK_NAME), name)
        vals.SetStringValue(api.key(PK_ORIGINAL_FILE_NAME), name)
        return vals

    def create_folder(self, parent_id: str, name: str) -> str:
        def op() -> str:
            api = self._api()
            vals = self._new_values(parent_id, name)
            vals.SetGuidValue(api.key(PK_CONTENT_TYPE), api.guid(CT_FOLDER))
            vals.SetGuidValue(api.key(PK_FORMAT), api.guid(FMT_PROPERTIES_ONLY))
            new_id = c_void_p()
            _vcall(self._content, api.port.IPortableDeviceContent,
                   "CreateObjectWithPropertiesOnly", 6, (c_void_p, POINTER(c_void_p)),
                   ctypes.cast(vals, c_void_p), byref(new_id))
            return _take_wstr(new_id.value or 0)
        return self._run("Создание папки", op)

    def delete(self, obj_id: str, recursive: bool) -> None:
        def op() -> None:
            api = self._api()
            coll = api.create(api.types.PortableDevicePropVariantCollection,
                              api.types.IPortableDevicePropVariantCollection)
            text = ctypes.create_unicode_buffer(obj_id)
            pv = _PropVariant()
            pv.vt = VT_LPWSTR
            ctypes.memmove(pv.value, byref(c_void_p(ctypes.addressof(text))),
                           ctypes.sizeof(c_void_p))
            # Коллекция копирует значение (PropVariantCopy) — буфер можно не держать.
            _vcall(coll, api.types.IPortableDevicePropVariantCollection, "Add", 5,
                   (c_void_p,), byref(pv))
            _vcall(self._content, api.port.IPortableDeviceContent, "Delete", 8,
                   (c_ulong, c_void_p, c_void_p),
                   DELETE_WITH_RECURSION if recursive else DELETE_NO_RECURSION,
                   ctypes.cast(coll, c_void_p), None)
        self._run("Удаление", op)

    def rename(self, obj_id: str, new_name: str) -> None:
        def op() -> None:
            api = self._api()
            vals = api.values()
            vals.SetStringValue(api.key(PK_ORIGINAL_FILE_NAME), new_name)
            vals.SetStringValue(api.key(PK_NAME), new_name)
            results = self._props.SetValues(obj_id, vals)
            # SetValues может «успешно» вернуть ошибку отдельного свойства.
            try:
                hr = results.GetErrorValue(api.key(PK_ORIGINAL_FILE_NAME)) & 0xFFFFFFFF
            except Exception:  # noqa: BLE001
                hr = 0
            if hr >= 0x80000000:
                raise _HResult(hr, "SetValues")
        try:
            self._run("Переименование", op)
        except (MtpDenied, MtpGone) as exc:
            # Многие MTP-серверы не дают менять имя — тогда перенос через ПК.
            raise MtpUnsupported(str(exc), exc.code) from exc

    # ---- передача
    def read(self, obj_id: str, on_chunk: Callable[[bytes], bool]) -> None:
        def op() -> None:
            api = self._api()
            stream = c_void_p()
            optimal = c_ulong(READ_CHUNK)
            _vcall(self._resources, api.port.IPortableDeviceResources, "GetStream", 5,
                   (c_wchar_p, c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_void_p)),
                   obj_id, byref(api.key(PK_RESOURCE_DEFAULT)), STGM_READ, byref(optimal),
                   byref(stream))
            ptr = stream.value or 0
            try:
                size = max(optimal.value, 64 * 1024)
                buf = ctypes.create_string_buffer(size)
                while True:
                    got = c_ulong(0)
                    _vcall(ptr, api.port.IStream if hasattr(api.port, "IStream") else _Seq,
                           "RemoteRead", 3, (c_void_p, c_ulong, POINTER(c_ulong)),
                           ctypes.cast(buf, c_void_p), size, byref(got))
                    if not got.value:
                        break
                    if not on_chunk(buf.raw[:got.value]):
                        break
            finally:
                _release(ptr)
        self._run("Чтение файла", op)

    def write(self, parent_id: str, name: str, size: int,
              next_chunk: Callable[[int], bytes | None]) -> bool:
        """Записать файл. False — отменено (объект не создаётся)."""
        def op() -> bool:
            api = self._api()
            vals = self._new_values(parent_id, name)
            vals.SetUnsignedLargeIntegerValue(api.key(PK_SIZE), size)
            vals.SetGuidValue(api.key(PK_CONTENT_TYPE), api.guid(CT_GENERIC_FILE))
            vals.SetGuidValue(api.key(PK_FORMAT), api.guid(FMT_UNSPECIFIED))
            stream = c_void_p()
            optimal = c_ulong(0)
            _vcall(self._content, api.port.IPortableDeviceContent,
                   "CreateObjectWithPropertiesAndData", 7,
                   (c_void_p, POINTER(c_void_p), POINTER(c_ulong), c_void_p),
                   ctypes.cast(vals, c_void_p), byref(stream), byref(optimal), None)
            ptr = stream.value or 0
            iface = api.port.IStream if hasattr(api.port, "IStream") else _Seq
            committed = False
            try:
                chunk = max(optimal.value, 64 * 1024)
                while True:
                    data = next_chunk(chunk)
                    if data is None:
                        _vcall(ptr, iface, "Revert", 9, ())
                        return False
                    if not data:
                        break
                    view = ctypes.create_string_buffer(data, len(data))
                    written = c_ulong(0)
                    _vcall(ptr, iface, "RemoteWrite", 4, (c_void_p, c_ulong, POINTER(c_ulong)),
                           ctypes.cast(view, c_void_p), len(data), byref(written))
                _vcall(ptr, iface, "Commit", 8, (c_ulong,), STGC_DEFAULT)
                committed = True
                return True
            finally:
                if not committed:
                    try:
                        _vcall(ptr, iface, "Revert", 9, ())
                    except Exception:  # noqa: BLE001
                        pass
                _release(ptr)
        return self._run("Запись файла", op)


class _Seq:
    """Запасное описание IStream, если его нет в библиотеке типов WPD."""
    __name__ = "IStream"
    _methods_: list = []


# ---------------------------------------------------------------- для session.py

SWITCH_HINTS = ("switch", "nintendo", "dbi")
_NAMES: dict[str, str] = {}


def available() -> bool:
    try:
        import importlib.util
        return importlib.util.find_spec("comtypes") is not None
    except Exception:  # noqa: BLE001
        return False


def _is_volume(device_id: str) -> bool:
    """Диск или флешка, которые Windows тоже показывает через WPD (не MTP-устройство)."""
    return "wpdbusenum" in device_id.lower()


def find_devices() -> list[tuple[str, str, None]]:
    """MTP-устройства: (название, идентификатор, None). Консоль Switch — первой.

    Диски и флешки пропускаются. Если среди устройств есть Switch (код производителя
    Nintendo — VID 057E — или название), возвращается только она: телефон по ошибке
    не откроется вместо консоли.
    """
    try:
        devices = _COM.call(lambda: _COM.api.list_devices())  # type: ignore[union-attr]
    except Exception as exc:  # noqa: BLE001
        log.warning("WPD: не удалось получить список устройств: %s", exc)
        return []
    found = [(f"{name}" if not maker or maker.lower() in name.lower() else f"{maker} {name}",
              dev_id, None) for dev_id, name, maker in devices if not _is_volume(dev_id)]
    _NAMES.update({dev_id: name for name, dev_id, _v in found})
    switch = [d for d in found if "vid_057e" in d[1].lower()
              or any(h in d[0].lower() for h in SWITCH_HINTS)]
    return switch or found


def open_device(device_id: str) -> WpdDevice:
    return WpdDevice(device_id, _NAMES.get(device_id, ""))


def method_slot(iface, name: str) -> int | None:
    """Номер метода в таблице по библиотеке типов (для проверки сборки)."""
    try:
        names = [m[1] for m in iface._methods_]
        base = 3
        parent = iface.__mro__[1]
        while parent is not None and hasattr(parent, "_methods_") and parent.__name__ != "IUnknown":
            base += len(parent._methods_)
            parent = parent.__mro__[1]
        return base + names.index(name) if name in names else None
    except Exception:  # noqa: BLE001
        return None
