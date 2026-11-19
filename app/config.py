"""Настройки приложения: один INI-файл рядом с исполняемым файлом.

Раньше использовался QSettings("PhotoDesk", "PhotoDesk"), который на Linux
писал в ~/.config и мог «терять» часть значений (разные рабочие каталоги,
несколько копий, очистка ~/.config). Теперь все настройки лежат в одном
файле ``photodesk.ini`` рядом с бинарником/скриптом — его легко найти,
скопировать и перенести.
"""

import os
import sys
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


def settings() -> QSettings:
    """Единая точка доступа к настройкам (INI рядом с бинарником)."""
    s = QSettings(str(config_path()), QSettings.Format.IniFormat)
    _migrate_from_legacy(s)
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
