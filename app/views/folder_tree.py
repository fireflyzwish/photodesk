import json
import logging
import os
import time
from pathlib import PureWindowsPath

from PySide6.QtCore import QMimeData, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDrag,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PySide6.QtWidgets import QHeaderView, QTreeWidget, QTreeWidgetItem

from app import theme
from app.paths import _is_under, _norm  # noqa: E402

logger = logging.getLogger(__name__)

_PLACEHOLDER_ROLE = int(Qt.ItemDataRole.UserRole) + 10
FOLDER_MIME = "application/x-photodesk-folders"
LIST_CHUNK = 300  # строк плоского списка за одну порцию


def _make_folder_icon(color: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.3)
    p.setPen(pen)
    p.setBrush(QBrush(QColor(color).darker(120)))
    path = QPainterPath()
    path.moveTo(2, 5)
    path.lineTo(6, 5)
    path.lineTo(7.5, 3.5)
    path.lineTo(13.5, 3.5)
    path.lineTo(13.5, 12.5)
    path.lineTo(2, 12.5)
    path.closeSubpath()
    p.drawPath(path)
    p.end()
    return QIcon(pm)


def _make_list_icon(color: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(color), 1.4))
    for y in (3.5, 8, 12.5):
        p.drawEllipse(QRectF(2, y - 1, 2, 2))
        p.drawLine(6, int(y), 14, int(y))
    p.end()
    return QIcon(pm)


def _make_tree_icon(color: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(color), 1.4))
    p.setBrush(Qt.BrushStyle.NoBrush)
    path = QPainterPath()
    path.moveTo(4, 2)
    path.lineTo(4, 13)
    path.moveTo(4, 5)
    path.lineTo(9, 5)
    path.moveTo(4, 10)
    path.lineTo(9, 10)
    p.drawPath(path)
    p.setBrush(QBrush(QColor(color)))
    p.setPen(Qt.PenStyle.NoPen)
    for y in (3, 8, 13):
        p.drawEllipse(QRectF(9, y - 1, 5, 2.4))
    p.end()
    return QIcon(pm)


def _make_tag_icon(color: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(color), 1.3))
    p.setBrush(QBrush(QColor(color).darker(120)))
    path = QPainterPath()
    path.moveTo(7.5, 2.5)
    path.lineTo(13.5, 2.5)
    path.lineTo(13.5, 8.5)
    path.lineTo(8, 14)
    path.lineTo(2.5, 8.5)
    path.closeSubpath()
    p.drawPath(path)
    p.setBrush(QBrush(theme.current()["window"]))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(QRectF(10.4, 4.6, 2.2, 2.2))
    p.end()
    return QIcon(pm)


def _make_rating_icon(color: str) -> QIcon:
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor(color), 1.1))
    p.setBrush(QBrush(QColor(color)))
    import math

    points = []
    for i in range(10):
        angle = math.pi / 2 + i * math.pi / 5
        radius = 6.0 if i % 2 == 0 else 2.6
        points.append(QPointF(8 + radius * math.cos(angle), 8 - radius * math.sin(angle)))
    p.drawPolygon(QPolygonF(points))
    p.end()
    return QIcon(pm)


# иконки кэшируются по цвету текущей темы
_LIST_ICON: dict[str, QIcon] = {}
_TREE_ICON: dict[str, QIcon] = {}
_FOLDER_ICON: dict[str, QIcon] = {}
_TAG_ICON: dict[str, QIcon] = {}
_RATING_ICON: dict[str, QIcon] = {}


def list_icon() -> QIcon:
    color = theme.current()["folder_icon"]
    if color not in _LIST_ICON:
        _LIST_ICON[color] = _make_list_icon(color)
    return _LIST_ICON[color]


def tree_icon() -> QIcon:
    color = theme.current()["folder_icon"]
    if color not in _TREE_ICON:
        _TREE_ICON[color] = _make_tree_icon(color)
    return _TREE_ICON[color]


def folder_icon() -> QIcon:
    color = theme.current()["folder_icon"]
    if color not in _FOLDER_ICON:
        _FOLDER_ICON[color] = _make_folder_icon(color)
    return _FOLDER_ICON[color]


def tag_icon() -> QIcon:
    color = theme.current()["folder_icon"]
    if color not in _TAG_ICON:
        _TAG_ICON[color] = _make_tag_icon(color)
    return _TAG_ICON[color]


def rating_icon() -> QIcon:
    color = theme.current()["folder_icon"]
    if color not in _RATING_ICON:
        _RATING_ICON[color] = _make_rating_icon(color)
    return _RATING_ICON[color]


class FolderTree(QTreeWidget):
    folderSelected = Signal(str)
    filesDropped = Signal(list, str)  # (file paths, target folder path)
    foldersMoved = Signal(list, str)  # (source folder paths, target folder path)
    folderContextMenuRequested = Signal(object, str)  # (global pos, path)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setHeaderHidden(True)
        self.setColumnCount(2)
        self.setIndentation(16)
        self.setRootIsDecorated(True)
        self.setAnimated(True)
        # Ctrl/Shift позволяют выбрать несколько папок для массовых операций
        # (теги/оценка) и перетаскивания сразу группы папок.
        self.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.currentItemChanged.connect(self._on_current_changed)
        self.itemExpanded.connect(self._on_item_expanded)
        self.itemExpanded.connect(self._on_item_expanded_record)
        self.itemCollapsed.connect(self._on_item_collapsed_record)
        self.verticalScrollBar().valueChanged.connect(self._on_scrolled)
        self._list_iter = None
        self._items: dict[str, QTreeWidgetItem] = {}
        self._pending: dict[str, list[str]] = {}
        self._order_of: dict[str, list[str]] = {}
        self._folder_of: dict[str, dict] = {}
        self._parent_of: dict[str, str | None] = {}
        self._count_of: dict[str, int] = {}
        self._key_by_norm: dict[str, str] = {}
        self._icon = None
        self._folders: list[dict] = []
        self._mode = "tree"
        self._selected_path: str | None = None
        # Настоящий пользовательский выбор (клик/клавиатура) должен
        # отличаться от программного select_path(): QApplication.mouseButtons()
        # к моменту currentChanged уже равен NoButton, поэтому ставить галочку
        # «пользователь кликнул» по состоянию кнопки ненадёжно.
        self._user_action_pending = False
        # Сигнал из дерева (в том числе программный select_path) помечаем,
        # чтобы отличать его от прямого вызова _on_folder_selected().
        self._emitting_from_tree = False
        # какие папки раскрыты/свёрнуты пользователем — восстанавливаем после
        # rebuild, иначе при переключении режимов (дерево ↔ теги) и перестройке
        # дерева ветки схлопываются/раскрываются заново
        self._expanded_paths: set[str] = set()
        self._collapsed_paths: set[str] = set()
        self._sort_key = "name"  # name | count | size | date
        self._sort_desc = False
        # принимаем перетаскиваемые файлы (drag&drop из сетки в папку)
        # и умеем сами перетаскивать папки внутри дерева
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QTreeWidget.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDropIndicatorShown(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

    @property
    def mode(self) -> str:
        return self._mode

    def setMode(self, mode: str):
        if mode == self._mode:
            return
        self._mode = mode
        if self._folders:
            self.rebuild(self._folders, self._sort_key, self._sort_desc)
            if self._selected_path:
                self.select_path(self._selected_path)

    def _make_item(self, path: str) -> QTreeWidgetItem:
        f = self._folder_of[path]
        count = self._count_of.get(path, 0)
        item = QTreeWidgetItem([f["name"], f"({count})"])
        item.setData(0, int(Qt.ItemDataRole.UserRole), path)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsDragEnabled)
        item.setToolTip(0, path)
        item.setIcon(0, self._icon)
        item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        item.setForeground(1, QBrush(theme.color("muted")))
        self._items[path] = item
        self._attach_children(item, path)
        return item

    def _attach_children(self, item: QTreeWidgetItem, path: str):
        """У папки с детьми — одна заглушка: стрелка видна, а сами элементы не созданы."""
        kids = self._order_of.get(path)
        if not kids:
            return
        self._pending[path] = kids
        placeholder = QTreeWidgetItem(["…"])
        placeholder.setData(0, _PLACEHOLDER_ROLE, True)
        placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
        item.addChild(placeholder)

    def _materialize(self, item: QTreeWidgetItem):
        """Создать детей папки, если они ещё не созданы (заглушку убираем)."""
        path = item.data(0, int(Qt.ItemDataRole.UserRole))
        kids = self._pending.pop(path, None)
        if kids is None:
            return
        for i in range(item.childCount() - 1, -1, -1):
            child = item.child(i)
            if child is not None and child.data(0, _PLACEHOLDER_ROLE):
                item.takeChild(i)
        for kid in kids:
            item.addChild(self._make_item(kid))

    def _on_item_expanded(self, item: QTreeWidgetItem):
        self._materialize(item)

    def _on_item_expanded_record(self, item: QTreeWidgetItem):
        path = item.data(0, int(Qt.ItemDataRole.UserRole))
        if path:
            p = str(path)
            self._expanded_paths.add(p)
            self._collapsed_paths.discard(p)

    def _on_item_collapsed_record(self, item: QTreeWidgetItem):
        path = item.data(0, int(Qt.ItemDataRole.UserRole))
        if path:
            p = str(path)
            self._expanded_paths.discard(p)
            self._collapsed_paths.add(p)

    def _list_entries(self, shown: list[dict]):
        """Порядок строк плоского списка: папки и (по дате) разделители годов."""
        prev_year = None
        for f in shown:
            if self._sort_key == "date":
                created = int(f.get("created", 0) or 0)
                year = time.localtime(created).tm_year if created > 0 else None
                if prev_year is not None and year != prev_year and year is not None:
                    yield ("spacer", year)
                if year is not None:
                    prev_year = year
            yield ("item", f["path"])

    def _fill_list(self, n: int | None):
        """Добавить следующие n строк списка (None — все оставшиеся)."""
        if self._list_iter is None:
            return
        count = 0
        for kind, value in self._list_iter:
            if kind == "spacer":
                spacer = QTreeWidgetItem([f"— {value} —", ""])
                spacer.setFlags(Qt.ItemFlag.NoItemFlags)
                spacer.setForeground(0, QBrush(theme.color("muted")))
                self.addTopLevelItem(spacer)
            else:
                self.addTopLevelItem(self._make_item(value))
            count += 1
            if n is not None and count >= n:
                return
        self._list_iter = None

    def _on_scrolled(self, value: int):
        if self._list_iter is not None and value >= self.verticalScrollBar().maximum() - 40:
            self._fill_list(LIST_CHUNK)

    def materialize_all(self):
        """Создать всё дерево целиком (для проверок и поиска по всем папкам)."""
        self._fill_list(None)
        stack = [self.topLevelItem(i) for i in range(self.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None:
                continue
            self._materialize(item)
            stack.extend(item.child(i) for i in range(item.childCount()))

    def _expand_to(self, key: str):
        """Раскрыть предков папки, чтобы её элемент появился (без сигналов)."""
        chain: list[str] = []
        cur: str | None = key
        while cur is not None and cur in self._folder_of:
            chain.append(cur)
            cur = self._parent_of.get(cur)
        for p in reversed(chain[1:]):
            item = self._items.get(p)
            if item is None:
                return
            self._materialize(item)
            item.setExpanded(True)

    def rebuild(self, folders: list[dict], sort_key: str | None = None, sort_desc: bool | None = None):
        if sort_key:
            self._sort_key = sort_key
        if sort_desc is not None:
            self._sort_desc = sort_desc
        self._folders = folders
        # программная перестройка не должна эмитить folderSelected:
        # при clear() Qt переносит current на другой элемент, что выглядело
        # бы как выбор пользователя (сброс поиска и загрузка чужой папки)
        self.blockSignals(True)
        try:
            self.clear()
            by_norm: dict[str, str] = {}
            for f in folders:
                by_norm.setdefault(_norm(f["path"]), f["path"])
            parent_of = self._derive_parents(folders, by_norm)
            # в древе у родителя показывается вся сумма поддерева — свои фото
            # плюс все подпапки (как в PhotoScape X: 6+265+199, а не 0)
            total = self._subtree_totals(folders, parent_of, "photo_count")
            size_total = None
            if self._sort_key == "size":
                size_total = self._subtree_totals(folders, parent_of, "photo_size")
            # пустые папки скрываем: в списке — без своих фото, в древе —
            # с пустым поддеревом (иначе ветки-пустышки засоряют вид)
            if self._mode == "list":
                shown = [f for f in folders if int(f["photo_count"]) > 0]
            else:
                shown = [f for f in folders if total[f["path"]] > 0]

            def _sort_key_of(f):
                if self._sort_key == "count":
                    return total.get(f["path"], 0)
                if self._sort_key == "size":
                    return size_total.get(f["path"], 0) if size_total else int(f.get("photo_size", 0) or 0)
                if self._sort_key == "date":
                    return int(f.get("created", 0) or 0)
                return (f.get("name") or "").lower()

            # сортируем только конечные (листовые) папки; контейнеры остаются
            # в алфавитном порядке, чтобы корневая папка не «забивала» список
            folder_by_path = {f["path"]: f for f in shown}
            children_of: dict[str, list[str]] = {}
            for f in shown:
                pp = parent_of.get(f["path"])
                if pp is not None and pp in folder_by_path:
                    children_of.setdefault(pp, []).append(f["path"])
            shown_set = {f["path"] for f in shown}

            def _leaf_key(p):
                fd = folder_by_path[p]
                if children_of.get(p):
                    return (1, (fd.get("name") or "").lower())
                return (0, _sort_key_of(fd))

            ordered: list[dict] = []
            order_of: dict[str, list[str]] = {}
            roots = [p for p in shown_set if parent_of.get(p) not in shown_set or parent_of.get(p) is None]
            # roots sorted by name for stable containers
            if self._sort_key in ("count", "size", "date"):
                roots_sorted = sorted(roots, key=lambda p: _sort_key_of(folder_by_path[p]), reverse=self._sort_desc)
            else:
                roots_sorted = sorted(roots, key=lambda p: (folder_by_path[p].get("name") or "").lower(), reverse=self._sort_desc)

            def _walk(p):
                ordered.append(folder_by_path[p])
                kids = [c for c in children_of.get(p, []) if c in shown_set]
                # листья — по выбранному ключу, контейнеры — по имени
                leaves = [c for c in kids if not children_of.get(c)]
                containers = [c for c in kids if children_of.get(c)]
                leaves_sorted = sorted(leaves, key=lambda c: _sort_key_of(folder_by_path[c]), reverse=self._sort_desc)
                cont_sorted = sorted(containers, key=lambda c: (folder_by_path[c].get("name") or "").lower())
                order_of[p] = leaves_sorted + cont_sorted
                for c in leaves_sorted + cont_sorted:
                    _walk(c)

            for r in roots_sorted:
                _walk(r)
            shown = ordered if ordered else shown

            self._icon = folder_icon()
            self._folder_of = {f["path"]: f for f in shown}
            self._parent_of = parent_of
            self._count_of = {f["path"]: (int(f["photo_count"]) if self._mode == "list" else total[f["path"]]) for f in shown}
            self._key_by_norm = {_norm(f["path"]): f["path"] for f in shown}
            self._items = {}
            self._pending = {}
            self._list_iter = None
            self._order_of = order_of

            if self._mode == "list":
                # плоский список: строки создаём порциями при прокрутке
                self.setRootIsDecorated(False)
                self.setIndentation(0)
                self._list_iter = self._list_entries(shown)
                self._fill_list(LIST_CHUNK)
                return

            # древо: создаём только корни; дети появляются при раскрытии папки
            self.setRootIsDecorated(True)
            self.setIndentation(20)
            for r in roots_sorted:
                item = self._make_item(r)
                self.addTopLevelItem(item)
            # по умолчанию корни свёрнуты; раскрываются только те, которые
            # пользователь действительно раскрывал (и не сворачивал обратно)
            for r in roots_sorted:
                if r in self._collapsed_paths or r not in self._expanded_paths:
                    continue
                root_item = self._items.get(r)
                if root_item is not None:
                    self._materialize(root_item)
                    root_item.setExpanded(True)
            for p in sorted(self._expanded_paths, key=lambda x: x.count(os.sep)):
                if p in roots_sorted or p not in self._folder_of:
                    continue
                chain: list[str] = []
                cur: str | None = p
                while cur is not None and cur in self._folder_of:
                    chain.append(cur)
                    cur = self._parent_of.get(cur)
                for node in reversed(chain):
                    node_item = self._items.get(node)
                    if node_item is None:
                        break
                    self._materialize(node_item)
                    node_item.setExpanded(True)
        finally:
            self.blockSignals(False)

    @staticmethod
    def _derive_parents(
        folders: list[dict], by_norm: dict[str, str]
    ) -> dict[str, str | None]:
        """Карта «папка → родитель»: поле parent + ближайший известный предок.

        Сравнения идут по нормализованным путям (C:/a == C:\\a в Windows).
        """
        paths_norm = set(by_norm.keys())
        parent_of: dict[str, str | None] = {}
        for f in folders:
            p = f["path"]
            np = _norm(p)
            stored = f.get("parent")
            best = None
            if stored:
                stored_n = _norm(stored)
                if stored_n in paths_norm and stored_n != np:
                    best = by_norm[stored_n]
            if best is None:
                # derive parent from path: find nearest known ancestor
                for ancestor in PureWindowsPath(np).parents:
                    s = _norm(str(ancestor))
                    if s in paths_norm:
                        best = by_norm[s]
                        break
            parent_of[p] = best
        return parent_of

    @staticmethod
    def _subtree_totals(
        folders: list[dict], parent_of: dict[str, str | None], field: str = "photo_count"
    ) -> dict[str, int]:
        """Сумма фото поддерева каждой папки: свои + все подпапки.

        Пост-обход без рекурсии (глубокое дерево не упрётся в лимит стека).
        """
        total = {f["path"]: int(f.get(field, 0) or 0) for f in folders}
        children_of: dict[str, list[str]] = {}
        for path, parent in parent_of.items():
            if parent and parent in total and path in total:
                children_of.setdefault(parent, []).append(path)
        for f in folders:
            if parent_of.get(f["path"]) is not None:
                continue  # обходим только верхние уровни
            stack = [(f["path"], False)]
            while stack:
                path, expanded = stack.pop()
                if expanded:
                    for child in children_of.get(path, ()):
                        total[path] += total[child]
                else:
                    stack.append((path, True))
                    stack.extend((c, False) for c in children_of.get(path, ()))
        return total

    def select_path(self, path: str):
        """Выбрать папку по абсолютному пути.

        Ищет элемент рекурсивно по всем уровням дерева, автоматически
        раскрывая родительские узлы. Возвращает True, если элемент найден
        и выбран; False — если он ещё не создан (ложа не построена).
        """
        self._selected_path = path
        key = self._key_by_norm.get(_norm(path))
        if key is None:
            return False
        if self._mode == "list":
            while key not in self._items and self._list_iter is not None:
                self._fill_list(LIST_CHUNK)
        else:
            self._expand_to(key)
        item = self._items.get(key)
        if item is not None:
            # Сигнал нужен (скрипты и восстановление последней папки!), но
            # _on_current_changed видит _user_action_pending=False и не
            # выбивает стартовую страницу случайным «кликоподобным» сигналом.
            self.setCurrentItem(item)
            return True
        return False

    def find_item_by_path(self, path: str):
        """Рекурсивный поиск QTreeWidgetItem по абсолютному пути.

        Автоматически раскрывает все родительские узлы на пути к цели,
        чтобы элемент стал доступен. Возвращает (item, key) или (None, None),
        если путь не найден в модели.
        """
        norm_path = _norm(path)
        key = self._key_by_norm.get(norm_path)
        if key is None:
            return None, None

        # Если элемент уже есть в кэше — просто раскрываем родителей
        item = self._items.get(key)
        if item is not None:
            self._expand_to(key)
            return item, key

        # Элемента ещё нет — нужно построить дерево до целевого пути.
        # Разбиваем путь на компоненты и идем от корня к цели.
        parts = norm_path.replace("\\", "/").split("/")
        # Находим корневой элемент (первый компонент пути, который есть в _items)
        current_item = None
        current_key = None

        # Сначала ищем среди top-level элементов
        for i in range(self.topLevelItemCount()):
            ti = self.topLevelItem(i)
            if ti is None:
                continue
            tp = ti.data(0, int(Qt.ItemDataRole.UserRole))
            if tp and _norm(str(tp)) == parts[0]:
                current_item = ti
                current_key = str(tp)
                break

        if current_item is None:
            return None, None

        # Раскрываем и спускаемся по цепочке компонентов пути
        idx = 1
        while idx < len(parts):
            if current_item is None:
                break
            # Раскрываем текущий элемент, если он еще не раскрыт
            if not current_item.isExpanded():
                self._materialize(current_item)
                current_item.setExpanded(True)
                self._expanded_paths.add(current_key or "")

            # Ищем дочерний элемент с подходящим именем
            found_child = None
            for i in range(current_item.childCount()):
                child = current_item.child(i)
                if child is None:
                    continue
                if child.data(0, _PLACEHOLDER_ROLE):
                    continue
                cp = child.data(0, int(Qt.ItemDataRole.UserRole))
                if cp and _norm(str(cp)) == "/".join(parts[: idx + 1]):
                    found_child = child
                    current_key = str(cp)
                    break

            if found_child is None:
                # Дочерний элемент не найден — путь недоступен
                return None, None

            current_item = found_child
            idx += 1

        if current_item is not None:
            self.setCurrentItem(current_item)
            return current_item, current_key

        return None, None

    def selected_folder_paths(self) -> list[str]:
        """Пути всех выделенных папок (в порядке дерева)."""
        out: list[str] = []
        seen: set[str] = set()
        for item in self._iter_items():
            if not item.isSelected():
                continue
            path = item.data(0, int(Qt.ItemDataRole.UserRole))
            if path and str(path) not in seen:
                seen.add(str(path))
                out.append(str(path))
        if not out:
            cur = self.currentItem()
            if cur is not None:
                path = cur.data(0, int(Qt.ItemDataRole.UserRole))
                if path:
                    out.append(str(path))
        return out

    def _on_context_menu(self, pos):
        item = self.itemAt(pos)
        if item is None or item.data(0, _PLACEHOLDER_ROLE):
            return
        path = item.data(0, int(Qt.ItemDataRole.UserRole))
        if not path:
            return
        # Правый клик по невыделенной строке делает её единственной
        # выбранной; по одной из группы — сохраняет групповое выделение.
        if not item.isSelected():
            self.blockSignals(True)
            try:
                self.clearSelection()
                item.setSelected(True)
                self.setCurrentItem(item)
            finally:
                self.blockSignals(False)
            self._selected_path = str(path)
        self.folderContextMenuRequested.emit(self.viewport().mapToGlobal(pos), str(path))

    def _iter_items(self):
        stack = [self.topLevelItem(i) for i in range(self.topLevelItemCount())]
        while stack:
            item = stack.pop()
            if item is None or item.data(0, _PLACEHOLDER_ROLE):
                continue
            yield item
            for i in range(item.childCount()):
                stack.append(item.child(i))

    def _mark_user_action(self):
        self._user_action_pending = True
        QTimer.singleShot(0, self._clear_user_action)

    def _clear_user_action(self):
        self._user_action_pending = False

    def mousePressEvent(self, event):
        self._mark_user_action()
        super().mousePressEvent(event)

    def keyPressEvent(self, event):
        self._mark_user_action()
        super().keyPressEvent(event)

    def _on_current_changed(self, current: QTreeWidgetItem | None, _prev):
        if current is None:
            return
        path = current.data(0, int(Qt.ItemDataRole.UserRole))
        if path:
            self._selected_path = path
            self._emitting_from_tree = True
            try:
                self.folderSelected.emit(path)
            finally:
                self._emitting_from_tree = False

    def mouseDoubleClickEvent(self, event):
        # Стандартный жест файлового менеджера: двойной клик по строке с
        # детьми раскрывает/сворачивает ветку. Placeholder-строки (без детей)
        # остаются только выбираемыми.
        pos = event.position().toPoint()
        item = self.itemAt(pos)
        if item is not None and item.childCount() > 0:
            item.setExpanded(not item.isExpanded())
        event.accept()

    # ------------------------------------------------------------- drag & drop
    @staticmethod
    def _extract_files(mime: QMimeData) -> list[str]:
        if not mime.hasUrls():
            return []
        files: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                p = url.toLocalFile()
                if p and os.path.exists(p):
                    files.append(p)
        return files

    @staticmethod
    def _folder_mime(paths: list[str]) -> QMimeData:
        mime = QMimeData()
        mime.setData(FOLDER_MIME, json.dumps(list(paths), ensure_ascii=False).encode("utf-8"))
        return mime

    @staticmethod
    def _extract_folders(mime: QMimeData) -> list[str]:
        if not mime.hasFormat(FOLDER_MIME):
            return []
        try:
            raw = bytes(mime.data(FOLDER_MIME)).decode("utf-8")
            data = json.loads(raw)
        except (TypeError, ValueError, UnicodeDecodeError):
            return []
        if not isinstance(data, list):
            return []
        out: list[str] = []
        for p in data:
            if not isinstance(p, str) or not p:
                continue
            if p not in out:
                out.append(p)
        return out

    @staticmethod
    def _folder_drop_sources(sources: list[str], target: str) -> list[str]:
        """Отфильтровать источники, которые можно перенести в target.

        Нельзя переносить папку в саму себя или в своего потомка, а также
        поверх уже существующей папки с тем же именем. Если выделены и
        родитель, и его потомок — переносим только родителя.
        """
        if not sources or not target:
            return []
        target_n = os.path.normpath(os.path.abspath(target))
        unique: list[str] = []
        for src in sources:
            src_n = os.path.normpath(os.path.abspath(src))
            if src_n not in unique:
                unique.append(src_n)
        # убрать вложенные в другой выбранный источник
        top = [
            src for src in unique
            if not any(
                other != src and _is_under(src, other)
                for other in unique
            )
        ]
        out: list[str] = []
        for src in top:
            if src == target_n or _is_under(target_n, src):
                continue
            if os.path.normpath(os.path.dirname(src)) == target_n:
                continue
            dest = os.path.join(target_n, os.path.basename(src))
            if os.path.exists(dest):
                continue
            out.append(src)
        # если среди выбранных был конфликт (цель внутри источника или
        # совпадение имён) — не переносим частично, просим выбрать иначе
        if len(out) != len(top):
            return []
        return out

    def _folder_at(self, pos) -> QTreeWidgetItem | None:
        item = self.itemAt(pos)
        if item is None:
            # пустое место под списком: целью считается выделенная папка —
            # иначе drop «мимо строки» отбрасывался с запрещающим курсором
            item = self.currentItem()
        # папка — это элемент с UserRole-путём; всё, что перетаскиваем, — файлы
        return item

    def startDrag(self, supportedActions):  # noqa: N802
        """Перетаскивание выбранных папок: свой MIME, чтобы не путать с фото."""
        paths = [p for p in self.selected_folder_paths() if os.path.isdir(p)]
        if not paths:
            return
        drag = QDrag(self)
        drag.setMimeData(self._folder_mime(paths))
        drag.exec(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event: QDragEnterEvent):
        mime = event.mimeData()
        if self._extract_folders(mime) or self._extract_files(mime):
            event.acceptProposedAction()
        else:
            event.ignore()

    def _accept_drag_move(self, event: QDragMoveEvent) -> bool:
        mime = event.mimeData()
        item = self._folder_at(event.position().toPoint())
        target = item.data(0, int(Qt.ItemDataRole.UserRole)) if item is not None else None
        if not target:
            return False
        folders = self._extract_folders(mime)
        if folders:
            if not self._folder_drop_sources(folders, str(target)):
                return False
        elif not self._extract_files(mime):
            return False
        # подсветка папки-цели; сигналы блокируем, иначе folderSelected
        # перезагрузит сетку прямо во время drag
        if item is not None and self.currentItem() is not item:
            self.blockSignals(True)
            self.setCurrentItem(item)
            self.blockSignals(False)
        return True

    def dragMoveEvent(self, event: QDragMoveEvent):
        if self._accept_drag_move(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        # drag отменён/ушёл — вернуть подсветку на текущую папку вида
        if self._selected_path:
            key = self._key_by_norm.get(_norm(self._selected_path))
            item = self._items.get(key) if key is not None else None
            if item is not None and self.currentItem() is not item:
                self.blockSignals(True)
                self.setCurrentItem(item)
                self.blockSignals(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent):
        mime = event.mimeData()
        item = self._folder_at(event.position().toPoint())
        if item is None:
            event.ignore()
            return
        target = item.data(0, int(Qt.ItemDataRole.UserRole))
        if not target:
            event.ignore()
            return
        folders = self._extract_folders(mime)
        if folders:
            sources = self._folder_drop_sources(folders, str(target))
            if not sources:
                event.ignore()
                return
            self.foldersMoved.emit(sources, str(target))
            event.acceptProposedAction()
            return
        files = self._extract_files(mime)
        if not files:
            event.ignore()
            return
        self.filesDropped.emit(files, str(target))
        event.acceptProposedAction()
