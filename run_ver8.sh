#!/usr/bin/env bash
# Рабочий запуск PhotoDesk ver8 с расширенным бюджетом ANN-кандидатов.
set -euo pipefail

cd "$(dirname "$0")"
export PHOTODESK_ANN_MAX_PAIRS=40000000
export DISPLAY="${DISPLAY:-:0}"
export QT_ACCESSIBILITY="${QT_ACCESSIBILITY:-1}"
export QT_AUTO_SCREEN_SCALE_FACTOR="${QT_AUTO_SCREEN_SCALE_FACTOR:-0}"
export QT_WAYLAND_RECONNECT="${QT_WAYLAND_RECONNECT:-1}"
# Wayland settings are inherited from the caller

exec .venv/bin/python3 main.py "$@"
