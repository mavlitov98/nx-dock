#!/usr/bin/env bash
# Запуск без установки (из папки проекта).
cd "$(dirname "${BASH_SOURCE[0]}")/../.." && exec python3 -m nxdock "$@"
