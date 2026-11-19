"""Настраиваемые шорткаты (T3.7)."""

from __future__ import annotations

from PySide6.QtCore import QSettings
from PySide6.QtGui import QKeySequence


DEFAULTS = {
    "open_folder": "Ctrl+O",
    "delete_selected": "Delete",
    "exit": "Ctrl+Q",
    "undo": "Ctrl+Z",
    "redo": "Ctrl+Y",
}


def load_keymap(settings: QSettings) -> dict[str, str]:
    out = dict(DEFAULTS)
    for k in DEFAULTS:
        v = settings.value(f"keymap/{k}")
        if v:
            out[k] = str(v)
    return out


def save_keymap(settings: QSettings, keymap: dict[str, str]):
    for k, v in keymap.items():
        settings.setValue(f"keymap/{k}", v)
    settings.sync()