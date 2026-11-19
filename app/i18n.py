"""Минимальная локализация (каркас)."""

LANGUAGES = {
    "ru": "Русский",
    "en": "English",
}

_current = "ru"


def set_language(lang: str):
    global _current
    if lang in LANGUAGES:
        _current = lang


def get_language() -> str:
    return _current


def t(key: str, default: str | None = None) -> str:
    # каркас: пока возвращаем default или key
    return default if default is not None else key