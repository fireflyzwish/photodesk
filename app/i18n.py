"""Локализация интерфейса: ru/en с каталогами JSON.

Каталоги лежат в ``app/translations``. Ключ — читаемый идентификатор,
значение — строка на языке. При отсутствии перевода ``t()`` возвращает
переданный по умолчанию русский текст (graceful fallback).
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

LANGUAGES = {
    "ru": "Русский",
    "en": "English",
}

_CATALOG_DIR = Path(__file__).resolve().parent / "translations"
_current = "ru"


@cache
def _catalog(lang: str) -> dict[str, str]:
    path = _CATALOG_DIR / f"{lang}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_language(lang: str) -> None:
    global _current
    if lang in LANGUAGES:
        _current = lang


def get_language() -> str:
    return _current


def t(key: str, default: str | None = None) -> str:
    value = _catalog(_current).get(key)
    if value:
        return value
    if default is not None:
        return default
    return _catalog("ru").get(key, key)
