#!/usr/bin/env bash
# Рабочий запуск PhotoDesk ver9 с расширенным бюджетом ANN-кандидатов.
set -euo pipefail

cd "$(dirname "$0")"
export PHOTODESK_ANN_MAX_PAIRS=40000000
# Display/Qt settings are inherited from the caller. Set them explicitly only
# if your session needs a non-default value, e.g. QT_QPA_PLATFORM=xcb.
export QT_ACCESSIBILITY="${QT_ACCESSIBILITY:-1}"
export QT_AUTO_SCREEN_SCALE_FACTOR="${QT_AUTO_SCREEN_SCALE_FACTOR:-0}"

exec .venv/bin/python3 main.py "$@"
