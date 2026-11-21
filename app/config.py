"""Настройки приложения: один INI-файл рядом с исполняемым файлом.

Раньше использовался QSettings("PhotoDesk", "PhotoDesk"), который на Linux
писал в ~/.config и мог «терять» часть значений (разные рабочие каталоги,
несколько копий, очистка ~/.config). Теперь все настройки лежат в одном
файле ``photodesk.ini`` рядом с бинарником/скриптом — его легко найти,
скопировать и перенести.
"""

import os
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QSettings


def config_dir() -> Path:
    """Каталог, где лежит исполняемый файл (или корень проекта в режиме исходников)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # main.py лежит в корне проекта
    return Path(__file__).resolve().parents[1]


def config_path() -> Path:
    # тесты и переносимые сборки могут указать отдельный файл настроек,
    # чтобы не затирать пользовательский photodesk.ini
    override = os.environ.get("PHOTODESK_CONFIG")
    if override:
        return Path(override).expanduser()
    return config_dir() / "photodesk.ini"


def _migrate_from_legacy(target: QSettings) -> None:
    """Разовый перенос старых настроек из QSettings("PhotoDesk","PhotoDesk")."""
    # изолированный файл (тесты/портативная сборка) не должен тянуть
    # настройки пользователя из ~/.config
    if os.environ.get("PHOTODESK_CONFIG") or config_path().exists():
        return
    legacy = QSettings("PhotoDesk", "PhotoDesk")
    if not legacy.allKeys():
        return
    for key in legacy.allKeys():
        target.setValue(key, legacy.value(key))
    target.sync()


# Один QSettings на один путь конфига. Раньше каждый вызов settings() создавал
# новый экземпляр со своим in-memory кэшем: диалог и главное окно могли
# перезаписать друг друга «старым» значением (lost update).
_settings_cache: dict[str, QSettings] = {}
_settings_lock = threading.RLock()


def settings() -> QSettings:
    """Единая точка доступа к настройкам (INI рядом с бинарником).

    Тесты изолируются через ``PHOTODESK_CONFIG``: смена пути создаёт новый
    экземпляр, поэтому кэш не мешает изоляции.
    """
    path = str(config_path())
    with _settings_lock:
        existing = _settings_cache.get(path)
        if existing is not None:
            existing.sync()  # подтянуть изменения других процессов перед чтением
            return existing
        s = QSettings(path, QSettings.Format.IniFormat)
        _migrate_from_legacy(s)
        _settings_cache[path] = s
        return s


def as_int(value, default: int = 0) -> int:
    """Безопасно привести значение настройки к int.

    INI-файл можно отредактировать вручную, поэтому ``int(str(value))`` без
    проверки ронял приложение на первом же обращении к испорченному ключу.
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def as_bool(value, default: bool = False) -> bool:
    """Безопасно привести значение настройки к bool.

    QSettings в IniFormat возвращает булевы как строки: ``bool("false")`` —
    это ``True``. Без явного разбора выключенная настройка молча включалась
    снова при следующем запуске (hash/enabled, cache/video и т.д.).
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default
