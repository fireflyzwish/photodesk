"""Безопасные значения для Qt-API с 32-битным int.

PySide6/shiboken передаёт аргументы Qt как C++ ``int``. Значение больше
2 147 483 647 (например, длительность видео в миллисекундах из битых метаданных
или счётчик прогресса) вызывает ``OverflowError``: в консоль печатается
``RuntimeWarning: libshiboken: Overflow`` и приложение продолжает работу с
обрезанным числом. Такие значения лучше ограничивать осознанно.
"""

from __future__ import annotations

INT32_MIN = -2_147_483_648
INT32_MAX = 2_147_483_647


def clamp_int32(value, default: int = 0) -> int:
    """Привести value к int в диапазоне int32 (нечисловое → default)."""
    try:
        v = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if v < INT32_MIN:
        return INT32_MIN
    if v > INT32_MAX:
        return INT32_MAX
    return v
