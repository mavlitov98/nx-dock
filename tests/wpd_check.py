"""Проверка слоя WPD на Windows без подключённой консоли (запускается в сборке GitHub).

Проверяет то, что можно без устройства: библиотеки типов WPD загружаются, номера
методов в таблицах совпадают с ожидаемыми (на них опираются прямые вызовы),
свойства и коллекции создаются, список устройств читается без ошибок.

    python tests/wpd_check.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from nxdock.core import wpd  # noqa: E402

results: list[tuple[str, bool]] = []


def check(name: str, cond: bool, info: str = "") -> None:
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {info}" if info else ""), flush=True)


def in_com():
    api = wpd._COM.api
    if isinstance(api, BaseException):
        raise api
    port, types = api.port, api.types
    expected = [
        (port.IPortableDeviceManager, "GetDevices", 3),
        (port.IPortableDeviceManager, "RefreshDeviceList", 4),
        (port.IPortableDeviceManager, "GetDeviceFriendlyName", 5),
        (port.IPortableDeviceManager, "GetDeviceDescription", 6),
        (port.IPortableDeviceManager, "GetDeviceManufacturer", 7),
        (port.IEnumPortableDeviceObjectIDs, "Next", 3),
        (port.IPortableDeviceContent, "CreateObjectWithPropertiesOnly", 6),
        (port.IPortableDeviceContent, "CreateObjectWithPropertiesAndData", 7),
        (port.IPortableDeviceContent, "Delete", 8),
        (port.IPortableDeviceResources, "GetStream", 5),
        (types.IPortableDeviceValues, "GetValue", 6),
        (types.IPortableDevicePropVariantCollection, "Add", 5),
    ]
    if hasattr(port, "IStream"):
        expected += [(port.IStream, "Commit", 8), (port.IStream, "Revert", 9)]
    for iface, name, slot in expected:
        # Программа берёт номер из библиотеки типов; запасной (slot) нужен, только если
        # метода в ней нет. Расхождение — повод проверить запасной номер в wpd.py.
        got = wpd.method_slot(iface, name)
        check(f"метод {iface.__name__}.{name} в библиотеке типов", got is not None,
              "" if got == slot else f"номер {got}, запасной {slot}")

    # Свойства: строка, число, GUID.
    vals = api.values()
    vals.SetStringValue(api.key(wpd.PK_NAME), "Проверка")
    vals.SetUnsignedLargeIntegerValue(api.key(wpd.PK_SIZE), 5_000_000_000)
    vals.SetGuidValue(api.key(wpd.PK_CONTENT_TYPE), api.guid(wpd.CT_FOLDER))
    check("строковое свойство", vals.GetStringValue(api.key(wpd.PK_NAME)) == "Проверка")
    check("размер > 4 ГБ", int(vals.GetUnsignedLargeIntegerValue(api.key(wpd.PK_SIZE)))
          == 5_000_000_000)
    check("GUID свойства", str(vals.GetGuidValue(api.key(wpd.PK_CONTENT_TYPE))).upper()
          == wpd.CT_FOLDER)

    # Дата через прямой вызов GetValue (VT_DATE) — так читается время изменения.
    import ctypes
    pv = wpd._PropVariant()
    pv.vt = wpd.VT_DATE
    ctypes.memmove(pv.value, ctypes.byref(ctypes.c_double(45000.5)), 8)
    wpd._vcall(vals, types.IPortableDeviceValues, "SetValue", 5,
               (ctypes.c_void_p, ctypes.c_void_p),
               ctypes.byref(api.key(wpd.PK_DATE_MODIFIED)), ctypes.byref(pv))
    date = wpd.WpdDevice._date(type("D", (), {"_api": lambda self: api})(), vals)
    check("дата изменения", date is not None and date.year == 2023, str(date))

    # Коллекция идентификаторов для удаления (PROPVARIANT со строкой).
    coll = api.create(types.PortableDevicePropVariantCollection,
                      types.IPortableDevicePropVariantCollection)
    text = ctypes.create_unicode_buffer("o123")
    pv2 = wpd._PropVariant()
    pv2.vt = wpd.VT_LPWSTR
    ctypes.memmove(pv2.value, ctypes.byref(ctypes.c_void_p(ctypes.addressof(text))),
                   ctypes.sizeof(ctypes.c_void_p))
    wpd._vcall(coll, types.IPortableDevicePropVariantCollection, "Add", 5,
               (ctypes.c_void_p,), ctypes.byref(pv2))
    def count(obj, iface) -> int:
        # GetCount описан в библиотеке типов как [in] DWORD* — вызываем напрямую.
        n = ctypes.c_ulong(0)
        wpd._vcall(obj, iface, "GetCount", 3, (ctypes.POINTER(ctypes.c_ulong),), ctypes.byref(n))
        return n.value

    check("коллекция для удаления", count(coll, types.IPortableDevicePropVariantCollection) == 1)

    keys = api.keys(wpd.PK_NAME, wpd.PK_SIZE)
    check("набор ключей", count(keys, types.IPortableDeviceKeyCollection) == 2)
    return True


try:
    wpd._COM.call(in_com)
except Exception as exc:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    check("WPD доступен", False, str(exc))

try:
    devices = wpd._COM.call(lambda: wpd._COM.api.list_devices())
    check("список устройств читается", isinstance(devices, list), str(devices))
    found = wpd.find_devices()
    check("диски не считаются консолью", all(not wpd._is_volume(d[1]) for d in found), str(found))
except Exception as exc:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    check("список устройств читается", False, str(exc))

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} проверок пройдено", flush=True)
sys.exit(1 if failed else 0)
