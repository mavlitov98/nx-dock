<div align="center">

<img src="nxdock/data/icons/io.github.nxdock.NXDock.svg" width="112" alt="NX Dock">

# NX Dock

Менеджер Nintendo Switch для Linux и Windows. Работает через [DBI](https://github.com/rashevskyv/dbi) по Wi-Fi или USB-кабелю.

![Linux](https://img.shields.io/badge/Linux-GTK_4_·_libadwaita-1f2430?logo=linux&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-10_·_11_%28бета%29-1f2430?logo=windows&logoColor=white)
[![Сборка Windows](https://github.com/mavlitov98/nx-dock/actions/workflows/windows.yml/badge.svg)](https://github.com/mavlitov98/nx-dock/actions/workflows/windows.yml)
![Python](https://img.shields.io/badge/Python-3.11+-1f2430?logo=python&logoColor=white)
![License](https://img.shields.io/github/license/mavlitov98/nx-dock?color=12b6ea)

<img src="docs/screenshots/mods.png" alt="Моды и читы" width="860">

</div>

## Возможности

- **Моды Atmosphère.** Установка из папки или ZIP, включение и отключение без удаления, проверка конфликтов, бэкапы.
- **Читы.** Каталог из [switch-cheats-db](https://github.com/HamletDuFromage/switch-cheats-db) с выбором версии игры, включение и выключение каждого чита, импорт `.txt`.
- **Файлы.** Две панели (ПК и SD-карта), drag & drop.
- **Сохранения.** DBI, JKSV и Checkpoint: бэкап и восстановление.
- **Homebrew.** Приложения и оверлеи на консоли: иконки, версии, обновление с GitHub с откатом.
- **Магазин homebrew.** Каталог [fortheusers](https://github.com/fortheusers/hb-appstore), больше 500 приложений: поиск, категории, установка, обновление и удаление. Установленное видно и в HB App Store на консоли.
- **Установка игр.** NSP, NSZ, XCI и XCZ, перетаскиванием файлов или папок.
- **Резервные копии SD.** Инкрементальные: повторная копия скачивает только изменённые файлы.
- **Место на SD.** Диаграмма по категориям и самые большие файлы.
- **[Ultra NX](https://github.com/Ultra-NX/UltraNX).** Обновление сборки с проверкой архива, бэкапом и откатом.

## Скриншоты

<table>
  <tr>
    <td><img src="docs/screenshots/connect-wifi.png" alt="Подключение по Wi-Fi"></td>
    <td><img src="docs/screenshots/connect-usb.png" alt="Подключение по USB"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/homebrew.png" alt="Homebrew на консоли"></td>
    <td><img src="docs/screenshots/store.png" alt="Магазин homebrew"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/files.png" alt="Файлы"></td>
    <td><img src="docs/screenshots/space.png" alt="Место на SD"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/backup.png" alt="Резервная копия SD"></td>
    <td><img src="docs/screenshots/ultranx.png" alt="Обновление Ultra NX"></td>
  </tr>
</table>

## Подключение

| Способ | Что выбрать в DBI | Особенности |
|---|---|---|
| Wi-Fi | «Запустить FTP-сервер» | Консоль находится кнопкой поиска |
| USB | «Запустить MTP-соединение» | Быстрее; SD-карта и установка игр доступны одновременно |

## Установка

### Linux

Нужны Ubuntu 25.10+ или другой дистрибутив с Python 3.11+, GTK 4.14+ и libadwaita 1.7+.

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gvfs-backends
git clone https://github.com/mavlitov98/nx-dock.git
cd nx-dock
packaging/linux/install.sh
```

После установки NX Dock появится в меню приложений, из терминала его запускает команда `nxdock`. При первом запуске программа скачивает базу названий игр, около 26 МБ.

Запуск без установки — `packaging/linux/run.sh`. Удаление — `packaging/linux/uninstall.sh`; настройки и резервные копии при этом остаются.

### Windows (бета)

Установщик `NX-Dock-…-setup.exe` собирается автоматически: в [Releases](https://github.com/mavlitov98/nx-dock/releases) для версий и во вкладке Actions для каждого коммита. Права администратора не нужны, Windows 10 и 11 (64-бит).

Работают и Wi-Fi, и USB-кабель. По кабелю NX Dock открывает консоль через Windows Portable Devices — так же, как Проводник, драйверы не нужны. Поддержка USB на Windows пока в бете: если что-то не так, приложите к сообщению файл `%LOCALAPPDATA%\NX Dock\nxdock.log`.

Собрать самостоятельно: в [MSYS2](https://www.msys2.org) (оболочка UCRT64) запустить `packaging/windows/build.sh` из папки проекта; для установщика нужен [Inno Setup 6](https://jrsoftware.org/isinfo.php).

## Данные

| Что | Linux | Windows |
|---|---|---|
| Настройки | `~/.config/nxdock/` | `%APPDATA%\NX Dock\` |
| Резервные копии | `~/Документы/NX Dock/` | `Документы\NX Dock\` |
| Кэш | `~/.cache/nxdock/` | `%LOCALAPPDATA%\NX Dock\cache\` |
| Журнал ошибок | вывод терминала | `%LOCALAPPDATA%\NX Dock\nxdock.log` |

Папку резервных копий можно поменять в настройках.

## Разработка

Тесты используют имитацию FTP-сервера DBI на [pyftpdlib](https://pypi.org/project/pyftpdlib/) и невидимый дисплей `gtk4-broadwayd`. Команды запуска написаны в начале каждого файла в `tests/`.

## Благодарности

- [DBI](https://github.com/rashevskyv/dbi) — FTP- и MTP-сервер на консоли.
- [blawar/titledb](https://github.com/blawar/titledb) — названия и обложки игр.
- [switch-cheats-db](https://github.com/HamletDuFromage/switch-cheats-db) — база читов (зеркало GBAtemp).
- [fortheusers](https://github.com/fortheusers/hb-appstore) — каталог магазина homebrew.

## Лицензия

[MIT](LICENSE)
