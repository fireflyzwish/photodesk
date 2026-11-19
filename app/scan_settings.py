"""Настройки фонового сканирования папок (хранятся в QSettings)."""

import json
import time

DEFAULTS = {
    "scan/startup": True,        # сканировать при запуске
    "scan/startup_delay_s": 15,  # отложить запуск на N секунд после открытия окна
    "scan/periodic": True,       # сканировать периодически
    "scan/interval_min": 10,     # период, минут
    "scan/full_every_h": 24,     # полное сканирование раз в N часов (0 — только вручную)
}


def load(settings) -> dict:
    """Текущие настройки с приведением типов (значения в QSettings бывают строками)."""
    cfg: dict = {}
    for key, default in DEFAULTS.items():
        raw = settings.value(key, default)
        try:
            if isinstance(default, bool):
                cfg[key] = raw if isinstance(raw, bool) else str(raw).lower() in ("true", "1")
            else:
                cfg[key] = int(raw)
        except (TypeError, ValueError):
            cfg[key] = default
    return cfg


def last_full_times(settings) -> dict[str, float]:
    """Когда каждый корень последний раз сканировался полностью (unix-время)."""
    try:
        data = json.loads(str(settings.value("scan/last_full", "{}")))
        return {str(k): float(v) for k, v in data.items()}
    except (TypeError, ValueError, AttributeError):
        return {}


def mark_full_done(settings, root: str):
    data = last_full_times(settings)
    data[root] = time.time()
    settings.setValue("scan/last_full", json.dumps(data))
