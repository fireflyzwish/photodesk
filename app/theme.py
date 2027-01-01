"""Темы оформления приложения (тёмная/светлая).

Палитра — единый источник цветов для QSS главного окна, карточного
делегата, дерева папок, просмотрщика и диалогов. Виды читают текущую
палитру через current(), поэтому смена темы применяется немедленно.
"""

import string

from PySide6.QtGui import QColor

# ---------------------------------------------------------------- палитры

DARK = {
    "name": "dark",
    "qfluent": "dark",
    "window": "#1e1e1e",
    "border": "#2a2a2a",
    "menu_hover": "#2a2a2a",
    "menu_pressed": "#333333",
    "text": "#d0d0d0",
    "text_bright": "#e8e8e8",
    "muted": "#9a9a9a",
    "faint": "#8a8a8a",
    "disabled": "#6a6a6a",
    "status_bg": "#1a1a1a",
    "hint": "#8a8a8a",
    "card_bg": "#262626",
    "card_hover": "#2d2d2d",
    "card_sel": "#1f3a4d",
    "card_border": "#3a3a3a",
    "card_placeholder": "#1f1f1f",
    "spacer": "#2f2f2f",
    "header_bg": "#1a1a1a",
    "accent": "#4cc2ff",
    "accent_dark": "#0d1b26",
    "viewer_bg": "#141414",
    "tree_hover": "#252525",
    "tree_sel": "#2a2a2a",
    "tree_alt": "#222222",
    "tree_bg": "#252525",
    # шрифт в дереве всегда белый: у выделенной папки фон чуть светлее,
    # читаемость обеспечивает белая обводка + белый текст
    "tree_text": "#ffffff",
    "panel_bg": "#1e1e1e",
    "btn_bg": "#2a2a2a",
    "btn_hover": "#333333",
    "btn_border": "#3a3a3a",
    "check_hover": "#555555",
    "thumb_checked_bg": "#1f3a4d",
    "folder_icon": "#c8c8c8",
    "stats_bg": "#0f2b3d",
    "stats_text": "#b7d4e6",
}

LIGHT = {
    "name": "light",
    "qfluent": "light",
    # светло-кремовая тема: тёплый фон, чёрные шрифты
    "window": "#f6f2e9",
    "border": "#d9d3c3",
    "menu_hover": "#ebe5d5",
    "menu_pressed": "#e2dbc8",
    "text": "#111111",
    "text_bright": "#000000",
    "muted": "#4a4a4a",
    "faint": "#5c5c5c",
    "disabled": "#9a9a9a",
    "status_bg": "#efeadd",
    "hint": "#5c5c5c",
    "card_bg": "#ffffff",
    "card_hover": "#f0ebdf",
    "card_sel": "#d3ebfa",
    "card_border": "#d8d2c2",
    "card_placeholder": "#efebe1",
    "spacer": "#e5dfcd",
    "header_bg": "#ebe6d7",
    "accent": "#0078d4",
    "accent_dark": "#ffffff",
    "viewer_bg": "#ece7db",
    "tree_hover": "#efe9d9",
    "tree_sel": "#e2dbc7",
    "tree_alt": "#f1ede2",
    "tree_bg": "#faf7ef",
    # чёрный шрифт в дереве (в том числе у выделенной папки)
    "tree_text": "#000000",
    "panel_bg": "#f0ece1",
    "btn_bg": "#e9e3d3",
    "btn_hover": "#e0d9c6",
    "btn_border": "#cdc6b1",
    "check_hover": "#b3ac97",
    "thumb_checked_bg": "#d3ebfa",
    "folder_icon": "#8a8a8a",
    "stats_bg": "#dcecf9",
    "stats_text": "#1e3a4c",
}

THEMES = {"dark": DARK, "light": LIGHT}

_current: dict = DARK


def current() -> dict:
    return _current


def set_theme(key: str) -> dict:
    """Переключить текущую тему, вернуть её палитру."""
    global _current
    _current = THEMES.get(key, DARK)
    return _current


def color(key: str) -> QColor:
    return QColor(_current[key])


# -------------------------------------------------------------------- QSS

_QSS_TEMPLATE = string.Template(
    """
QMenuBar {
    background: $window;
    color: $text;
    border-bottom: 1px solid $border;
    padding: 0px 4px;
}
QMenuBar::item {
    background: transparent;
    padding: 2px 10px;
    border-radius: 4px;
}
QMenuBar::item:selected {
    background: $menu_hover;
}
QMenuBar::item:pressed {
    background: $menu_pressed;
}
QMenu {
    background: $window;
    color: $text;
    border: 1px solid $border;
    padding: 4px;
}
QMenu::item {
    padding: 6px 24px 6px 16px;
    border-radius: 4px;
    margin: 2px 4px;
}
QMenu::item:selected {
    background: $menu_hover;
}
QMenu::item:disabled {
    color: $muted;
    background: transparent;
}
QMenu::separator {
    height: 1px;
    background: $border;
    margin: 4px 8px;
}
QWidget#panel {
    background: $panel_bg;
    border-right: 1px solid $border;
}
QWidget#editTop {
    background: $window;
    border-bottom: 1px solid $border;
}
QWidget#editPanel {
    background: $panel_bg;
    border-right: 1px solid $border;
}
QWidget#infoPanel {
    background: $panel_bg;
    border-left: 1px solid $border;
}
QLabel#panelTitle {
    color: $muted;
    font-size: 12px;
    font-weight: bold;
}
QWidget#panelHeader {
    background: $panel_bg;
    border-bottom: 1px solid $border;
}
QPushButton#panelCollapseBtn, QPushButton#panelRailBtn {
    background: $btn_bg;
    color: $text;
    border: 1px solid $btn_border;
    border-radius: 6px;
    font-size: 16px;
    font-weight: bold;
    padding: 0;
}
QPushButton#panelCollapseBtn:hover, QPushButton#panelRailBtn:hover {
    background: $btn_hover;
    border-color: $accent;
}
QPushButton#panelCollapseBtn:pressed, QPushButton#panelRailBtn:pressed {
    background: $accent;
    color: $accent_dark;
}
QLabel#photoName {
    color: $text_bright;
    font-size: 14px;
    font-weight: bold;
}
QWidget#thumbStrip {
    background: transparent;
    border: none;
}
QPushButton#thumbBtn {
    background: transparent;
    border: 2px solid transparent;
    border-radius: 4px;
    padding: 0;
}
QPushButton#thumbBtn:hover {
    border: 2px solid $check_hover;
}
QPushButton#starBtn {
    background: transparent; border: none; padding: 0;
    color: $muted; font-size: 20px;
}
QPushButton#starBtn:checked {
    color: #ffc857;
}
QPushButton#starBtn:hover {
    color: #ffd98a;
}
QLabel#cropHint {
    color: $muted;
    font-size: 10px;
}
QPushButton#cropLockBtn {
    background: transparent;
    border: 1px solid $btn_border;
    border-radius: 4px;
    padding: 3px 6px;
    font-size: 11px;
}
QPushButton#thumbBtn:checked {
    border: 2px solid $accent;
    background: $thumb_checked_bg;
}
QStatusBar {
    background: $status_bg;
    color: $muted;
}
QSplitter::handle {
    background: $border;
    width: 1px;
}
QLabel#emptyHint {
    color: $hint;
    font-size: 15px;
}
/* пустая страница: иначе остаётся дефолтный светло-серый фон палитры */
QWidget#emptyPage {
    background: $window;
}
QLabel#panelHeader {
    color: $muted;
    font-size: 12px;
    border: none;
}
QWidget#statsBar {
    background: $stats_bg;
    border-bottom: 1px solid $border;
}
QLabel#statsLabel {
    color: $stats_text;
    font-size: 12px;
    border: none;
}
QLabel#exifHint {
    color: $hint;
    font-size: 11px;
    border: none;
}
QWidget#toolbar {
    background: $window;
    border-bottom: 1px solid $border;
}
QTreeWidget#folderTree {
    border: none;
    background: transparent;
}
QTreeWidget#folderTree::item {
    padding: 5px 4px;
    border-radius: 4px;
    color: $tree_text;
}
QTreeWidget#folderTree::item:hover {
    background: $tree_hover;
}
QTreeWidget#folderTree::item:selected {
    background: $tree_sel;
    color: $tree_text;
}
/* стрелки раскрытия: при стилизованной ветке Qt перестаёт рисовать стандартные,
   поэтому картинки задаём явно (см. _arrow_png) */
QTreeWidget#folderTree::branch {
    background: transparent;
}
QTreeWidget#folderTree::branch:has-children:!has-siblings:closed,
QTreeWidget#folderTree::branch:closed:has-children:has-siblings {
    image: url($arrow_closed);
}
QTreeWidget#folderTree::branch:open:has-children:!has-siblings,
QTreeWidget#folderTree::branch:open:has-children:has-siblings {
    image: url($arrow_open);
}
/* область отступа у выделенной строки: иначе под прозрачной веткой
   просвечивает дефолтный синий Highlight палитры */
QTreeWidget#folderTree::branch:selected {
    background: $tree_sel;
}
/* панель тегов: тот же стиль, что у дерева папок (плоский список) */
QTreeWidget#tagList {
    border: none;
    background: transparent;
}
QTreeWidget#tagList::item {
    padding: 5px 4px;
    border-radius: 4px;
    color: $tree_text;
}
QTreeWidget#tagList::item:hover {
    background: $tree_hover;
}
QTreeWidget#tagList::item:selected {
    background: $tree_sel;
    color: $tree_text;
}
/* холст сетки фото: фон цвета окна темы (viewport списка иначе
   остаётся белым/серым из палитры приложения) */
QListView#photoGrid {
    background: $window;
    border: none;
}
"""
)


def _arrow_png(kind: str, color: str) -> str:
    """Путь к PNG-стрелке (закрытая/открытая ветка) нужного цвета; кэшируется в temp."""
    import os
    import tempfile

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPainter, QPainterPath, QPixmap

    path = os.path.join(tempfile.gettempdir(), f"photodesk_arrow_{kind}_{color.lstrip('#')}.png")
    if not os.path.exists(path):
        pm = QPixmap(12, 12)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        tri = QPainterPath()
        if kind == "open":
            tri.moveTo(2.5, 4.5)
            tri.lineTo(9.5, 4.5)
            tri.lineTo(6.0, 8.5)
        else:
            tri.moveTo(4.5, 2.5)
            tri.lineTo(8.5, 6.0)
            tri.lineTo(4.5, 9.5)
        tri.closeSubpath()
        p.drawPath(tri)
        p.end()
        pm.save(path, "PNG")
    return path.replace("\\", "/")


def build_qss(palette: dict | None = None) -> str:
    pal = palette or _current
    values = dict(pal)
    values["arrow_closed"] = _arrow_png("closed", pal["muted"])
    values["arrow_open"] = _arrow_png("open", pal["muted"])
    return _QSS_TEMPLATE.substitute(values)


# ------------------------------------------------------------ диалог папок

_DIALOG_QSS_TEMPLATE = string.Template(
    """
QDialog { background: $window; }
QLabel { color: $text; border: none; }
QTreeWidget {
    background: $tree_bg; color: $tree_text;
    border: 1px solid $border; border-radius: 6px;
    alternate-background-color: $tree_alt;
}
QTreeWidget::item { padding: 4px 2px; color: $tree_text; }
QTreeWidget::item:selected { background: $tree_sel; color: $tree_text; }
QTreeWidget::branch:selected { background: $tree_sel; }
QRadioButton { color: $text; spacing: 8px; }
QCheckBox { color: $text; spacing: 8px; }
QGroupBox {
    color: $text; border: 1px solid $border; border-radius: 6px;
    margin-top: 10px; padding: 12px 10px 8px 10px;
}
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: $muted; }
QSpinBox {
    background: $btn_bg; color: $text; border: 1px solid $btn_border;
    border-radius: 4px; padding: 3px 6px;
}
QRadioButton::indicator { width: 14px; height: 14px; }
QPushButton {
    background: $btn_bg; color: $text;
    border: 1px solid $btn_border; border-radius: 6px;
    padding: 6px 14px;
}
QPushButton:hover { background: $btn_hover; }
QPushButton:pressed { background: $accent; color: $accent_dark; }
QPushButton:disabled { color: $disabled; }
"""
)


def build_dialog_qss(palette: dict | None = None) -> str:
    return _DIALOG_QSS_TEMPLATE.substitute(palette or _current)
