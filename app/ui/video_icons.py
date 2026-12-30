"""Тематические SVG-иконки для панели управления видео."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

_ICONS_DIR = Path(__file__).resolve().parent.parent / "assets" / "icons"
_CACHE: dict[tuple[str, str, int], QPixmap] = {}


def video_icon(name: str, color: str, size: int = 20) -> QIcon:
    """Вернуть QIcon из ``assets/icons/<name>.svg``, окрашенный в ``color``.

    В SVG используется ``currentColor``: подставляем цвет текущей темы и
    рендерим в QPixmap с двукратным запасом для чёткости на HiDPI.
    """
    key = (name, color, size)
    pixmap = _CACHE.get(key)
    if pixmap is None:
        path = _ICONS_DIR / f"{name}.svg"
        try:
            svg = path.read_text(encoding="utf-8").replace("currentColor", color)
            renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
            scale = 2
            pixmap = QPixmap(size * scale, size * scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            try:
                renderer.render(painter)
            finally:
                painter.end()
            pixmap.setDevicePixelRatio(scale)
            _CACHE[key] = pixmap
        except Exception:
            return QIcon()
    return QIcon(pixmap)


def clear_video_icon_cache() -> None:
    """Сбросить кэш (например, после смены темы/в тестах)."""
    _CACHE.clear()


def icon_size(size: int = 20) -> QSize:
    return QSize(size, size)
