"""Панель тегов и диалог назначения тегов (Picasa-подобные «Ключевые слова»)."""

import logging
import zlib

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import PushButton

from app import theme
from app.i18n import t

_ORIGINAL_QMENU_EXEC = QMenu.exec
from app.catalog import Catalog
from app.views.folder_tree import tag_icon

logger = logging.getLogger(__name__)


_TAG_COLORS: dict[str, str] = {}


def set_custom_tag_colors(colors: dict[str, str]) -> None:
    """Загрузить заданные пользователем цвета перед отрисовкой ярлыков."""
    _TAG_COLORS.clear()
    _TAG_COLORS.update({name: color for name, color in colors.items() if color})
    _TAG_ICON_CACHE.clear()


def tag_color(name: str) -> QColor:
    """Стабильный цвет тега: заданный пользователем или из имени."""
    custom = _TAG_COLORS.get(name) or _TAG_COLORS.get(name.casefold())
    if custom:
        color = QColor(custom)
        if color.isValid():
            return color
    hue = zlib.crc32(name.encode("utf-8")) % 360
    return QColor.fromHsv(hue, 170, 235)


_TAG_ICON_CACHE: dict[str, QIcon] = {}


def tag_label_icon(name: str) -> QIcon:
    """Цветной ярлык-тег: заливка цветом тега, отверстие прозрачное."""
    icon = _TAG_ICON_CACHE.get(name)
    if icon is not None:
        return icon
    color = tag_color(name)
    pm = QPixmap(16, 16)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(color.darker(125), 1.0))
    p.setBrush(color)
    path = QPainterPath()
    path.moveTo(7.5, 2.5)
    path.lineTo(13.5, 2.5)
    path.lineTo(13.5, 8.5)
    path.lineTo(8, 14)
    path.lineTo(2.5, 8.5)
    path.closeSubpath()
    p.drawPath(path)
    # отверстие ярлыка — вырезать прозрачным (CompositionMode_Clear)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(QRectF(10.4, 4.6, 2.2, 2.2))
    p.end()
    icon = QIcon(pm)
    _TAG_ICON_CACHE[name] = icon
    return icon


def _tag_row_widget(box: "_TagCheckBox") -> QWidget:
    """Строка тега: цветной ярлык отдельно от чекбокса, чтобы не накладываться."""
    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)
    chip = QLabel()
    chip.setPixmap(tag_label_icon(box.text()).pixmap(16, 16))
    chip.setFixedWidth(24)
    chip.setStyleSheet("padding-left: 2px; padding-right: 6px;")
    chip.setToolTip(t('ui_d71b1dff8ff4', "Цвет тега"))
    lay.addWidget(chip)
    # Отступ между индикатором и текстом: цветной ярлык не должен визуально
    # сливаться с первой буквой тега в узкой колонке диалога.
    box.setStyleSheet("QCheckBox { spacing: 10px; }")
    lay.addWidget(box, 1)
    return row


class _TagCheckBox(QCheckBox):
    """Чекбокс тега: клик пользователя — только «поставить/снять».

    Qt с tristate кликает по кругу Unchecked → Partial → Checked; штрих из
    первого клика apply() игнорирует — тег «не применялся». Штрих остаётся
    индикацией «тег есть не у всех выделенных» при открытии диалога.
    """

    _last_index = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.siblings = []

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        siblings = self.siblings
        try:
            idx = siblings.index(self)
        except ValueError:
            idx = 0
        new_state = (
            Qt.CheckState.Unchecked
            if self.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )
        mods = QApplication.keyboardModifiers()
        if (
            mods & Qt.KeyboardModifier.ShiftModifier
            and _TagCheckBox._last_index is not None
            and siblings
        ):
            start, end = sorted((_TagCheckBox._last_index, idx))
            for i in range(start, end + 1):
                if 0 <= i < len(siblings):
                    siblings[i].setCheckState(new_state)
        else:
            self.setCheckState(new_state)
        _TagCheckBox._last_index = idx
        event.accept()

    def mouseReleaseEvent(self, event):
        # не даём Qt повторно переключить состояние (уже сделано в mousePressEvent)
        event.accept()

    def nextCheckState(self):
        if self.checkState() == Qt.CheckState.Checked:
            self.setCheckState(Qt.CheckState.Unchecked)
        else:
            self.setCheckState(Qt.CheckState.Checked)


class _NameDialog(QDialog):
    """Маленький диалог «введите имя» (новый тег / переименование)."""

    def __init__(self, title: str, label: str, initial: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setStyleSheet(theme.build_dialog_qss())
        self.setMinimumSize(340, 160)
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)
        root.addWidget(QLabel(label))
        self.edit = QLineEdit(initial)
        self.edit.selectAll()
        root.addWidget(self.edit)
        root.addStretch(1)
        btns = QHBoxLayout()
        btns.setContentsMargins(0, 8, 0, 0)
        btns.addStretch(1)
        cancel = QPushButton(t('ui_0ec753be8df9', "Отмена"))
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        root.addLayout(btns)
        self.edit.returnPressed.connect(self.accept)

    def name(self) -> str:
        return self.edit.text().strip()


class TagPanel(QWidget):
    """Список тегов со счётчиками в левой панели (третий режим переключателя).

    Как панель папок: клик по тегу фильтрует ленту, контекстное меню —
    переименование и удаление тега, кнопка внизу — создание нового.
    """

    tagSelected = Signal(str)   # '' — выбор снят (показаны «Все теги»)
    tagsChanged = Signal()      # тег создан/переименован/удалён — обновить счётчики

    def __init__(self, catalog: Catalog, parent=None):
        super().__init__(parent)
        self._catalog = catalog

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.tree = QTreeWidget()
        self.tree.setObjectName("tagList")
        self.tree.setHeaderHidden(True)
        self.tree.setColumnCount(2)
        self.tree.setIndentation(0)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.tree.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setStretchLastSection(False)
        self.tree.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.tree.customContextMenuRequested.connect(self._on_context_menu)
        self.tree.currentItemChanged.connect(self._on_current_changed)
        layout.addWidget(self.tree, 1)

        add_btn = PushButton(t("new_tag", "Новый тег…"))
        add_btn.clicked.connect(self._on_add)
        layout.addWidget(add_btn)

    # ------------------------------------------------------------------ данные

    def refresh(self):
        """Перечитать теги из каталога (после скана/назначения/удаления)."""
        self.setTags(self._catalog.list_tags())

    def setTags(self, tags: list[tuple[str, int]]):
        """Перерисовать список: [(name, count), ...] + пункт «Все теги»."""
        set_custom_tag_colors(self._catalog.colors_for_tags([name for name, _n in tags]))
        current = self.currentTag()
        self.tree.blockSignals(True)
        self.tree.clear()
        top = QTreeWidgetItem(["Все теги", ""])
        top.setData(0, Qt.ItemDataRole.UserRole, "")
        top.setIcon(0, tag_icon())
        self.tree.addTopLevelItem(top)
        for name, count in tags:
            item = QTreeWidgetItem([name, str(count)])
            item.setData(0, Qt.ItemDataRole.UserRole, name)
            item.setToolTip(0, name)
            item.setIcon(0, tag_label_icon(name))
            self.tree.addTopLevelItem(item)
        # восстановить выбор (после переименования тег мог исчезнуть)
        target = None
        if current:
            for i in range(self.tree.topLevelItemCount()):
                it = self.tree.topLevelItem(i)
                if it is not None and it.data(0, Qt.ItemDataRole.UserRole) == current:
                    target = it
                    break
        final = target if target is not None else self.tree.topLevelItem(0)
        if final is not None:
            self.tree.setCurrentItem(final)
        self.tree.blockSignals(False)

    def currentTag(self) -> str:
        item = self.tree.currentItem()
        if item is None:
            return ""
        return item.data(0, Qt.ItemDataRole.UserRole) or ""

    def selectTag(self, tag: str):
        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            if item is not None and (item.data(0, Qt.ItemDataRole.UserRole) or "") == tag:
                self.tree.setCurrentItem(item)
                return
        first = self.tree.topLevelItem(0)
        if first is not None:
            self.tree.setCurrentItem(first)

    def selectTagSilently(self, tag: str):
        """Выбрать тег без эмита tagSelected (главное окно уходит в папку/обзор)."""
        self.tree.blockSignals(True)
        self.selectTag(tag)
        self.tree.blockSignals(False)

    # ------------------------------------------------------------------ слоты

    def _on_current_changed(self, current: QTreeWidgetItem | None, _prev):
        if current is None:
            self.tagSelected.emit("")
        else:
            self.tagSelected.emit(current.data(0, Qt.ItemDataRole.UserRole) or "")

    def _on_add(self):
        dlg = _NameDialog("Новый тег", "Имя нового тега:", parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.name():
            self._catalog.add_tag(dlg.name())
            self.tagsChanged.emit()

    def _on_context_menu(self, pos):
        item = self.tree.itemAt(pos)
        if item is None:
            return
        # ПКМ по невыделенному тегу должен действовать на него, а не на
        # оставшийся выделенным другой тег.
        if not item.isSelected():
            self.tree.blockSignals(True)
            self.tree.clearSelection()
            item.setSelected(True)
            self.tree.setCurrentItem(item)
            self.tree.blockSignals(False)
        # выделенные теги (без пункта «Все теги»)
        selected_tags = [
            (it.data(0, Qt.ItemDataRole.UserRole) or "")
            for it in self.tree.selectedItems()
        ]
        selected_tags = [t for t in selected_tags if t]
        if not selected_tags:
            tag = item.data(0, Qt.ItemDataRole.UserRole) or ""
            if tag:
                selected_tags = [tag]
        if not selected_tags:
            return
        menu = QMenu(self)
        rename_act = None
        if len(selected_tags) == 1:
            rename_act = menu.addAction(t('ui_abd2de88a5bd', "Переименовать…"))
        delete_act = menu.addAction(
            "Удалить" if len(selected_tags) == 1 else f"Удалить ({len(selected_tags)})"
        )
        if QMenu.exec is not _ORIGINAL_QMENU_EXEC:
            chosen = QMenu.exec(menu, self.tree.viewport().mapToGlobal(pos))
        else:
            chosen = menu.exec(self.tree.viewport().mapToGlobal(pos))
        if chosen is rename_act and selected_tags:
            tag = selected_tags[0]
            dlg = _NameDialog(
                "Переименовать тег", "Новое имя тега:", initial=tag, parent=self
            )
            if dlg.exec() == QDialog.DialogCode.Accepted and dlg.name():
                self._catalog.rename_tag(tag, dlg.name())
                self.tagsChanged.emit()
        elif chosen is delete_act:
            for tag in selected_tags:
                self._catalog.delete_tag(tag)
            self.tagsChanged.emit()


class TagsDialog(QDialog):
    """Назначить/снять теги у выделенных фото.

    Чек-список существующих тегов (галочка — всем выделенным, штрих —
    части, пусто — никому) плюс поле для нового тега.
    """

    def __init__(self, catalog: Catalog, paths: list[str], parent=None):
        super().__init__(parent)
        self._catalog = catalog
        self._paths = list(paths)
        _TagCheckBox._last_index = None
        self.setWindowTitle(t('ui_8802065ad955', "Теги выделенных фото"))
        self.setStyleSheet(theme.build_dialog_qss())
        self.resize(520, 340)
        self.setMinimumSize(460, 300)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        muted = f"color: {theme.current()['muted']};"
        head = QLabel(t("selected_photos", "Фотографий выделено: {}").format(len(self._paths)))
        head.setStyleSheet(muted)
        root.addWidget(head)

        # поле нового тега
        new_row = QHBoxLayout()
        new_row.setSpacing(6)
        self._new_edit = QLineEdit()
        self._new_edit.setPlaceholderText(t('ui_2731b88613cb', "Новый тег…"))
        new_row.addWidget(self._new_edit, 1)
        add_btn = QPushButton(t('ui_559a87f7cc13', "Добавить"))
        add_btn.clicked.connect(self._on_add_new)
        new_row.addWidget(add_btn)
        root.addLayout(new_row)

        # чек-список существующих тегов: две колонки, до 5 строк в колонке,
        # остальное — через полосу прокрутки
        counts = catalog.tag_counts_for(self._paths)
        self._counts = counts
        self._checks: list[_TagCheckBox] = []
        tags = [name for name, _n in catalog.list_tags()]
        set_custom_tag_colors(catalog.colors_for_tags(tags))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        grid = QGridLayout(container)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(4)
        scroll.setWidget(container)
        # высота под ~7 строк чекбоксов с запасом
        scroll.setFixedHeight(5 * 30 + 10)
        self._tag_grid = grid
        for i, tag in enumerate(tags):
            n = counts.get(tag, 0)
            box = _TagCheckBox(tag)
            if n >= len(self._paths):
                state = Qt.CheckState.Checked
            elif n > 0:
                state = Qt.CheckState.PartiallyChecked
            else:
                state = Qt.CheckState.Unchecked
            box.setTristate(True)
            box.setCheckState(state)
            if n:
                box.setToolTip(f"Помечено: {n} из {len(self._paths)}")
            self._checks.append(box)
            grid.addWidget(_tag_row_widget(box), i // 2, i % 2)
        for b in self._checks:
            b.siblings = self._checks
        if not tags:
            hint = QLabel(t('ui_8fbd5906a4bd', "Тегов пока нет — введите новый выше."))
            hint.setStyleSheet(muted)
            grid.addWidget(hint, 0, 0)
        root.addWidget(scroll)
        root.addStretch(1)

        btns = QHBoxLayout()
        btns.setContentsMargins(0, 8, 0, 0)
        btns.addStretch(1)
        cancel = QPushButton(t('ui_0ec753be8df9', "Отмена"))
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        btns.addWidget(cancel)
        btns.addWidget(ok)
        root.addLayout(btns)
        self._new_edit.returnPressed.connect(self.accept)

    # ------------------------------------------------------------------ слоты

    def _on_add_new(self):
        """Кнопка «Добавить»: вставить поле нового тега в чек-список."""
        name = self._new_edit.text().strip()
        if not name:
            return
        for box in self._checks:
            if box.text().lower() == name.lower():
                box.setCheckState(Qt.CheckState.Checked)
                self._new_edit.clear()
                return
        box = _TagCheckBox(name)
        box.setCheckState(Qt.CheckState.Checked)
        self._checks.append(box)
        idx = len(self._checks) - 1
        self._tag_grid.addWidget(_tag_row_widget(box), idx // 2, idx % 2)
        for b in self._checks:
            b.siblings = self._checks
        self._new_edit.clear()

    def apply(self):
        """Зафиксировать выбор: создать новый тег, назначить/снять остальные."""
        add: list[str] = []
        remove: list[str] = []
        new_name = self._new_edit.text().strip()
        if new_name:
            add.append(new_name)
        for box in self._checks:
            state = box.checkState()
            if state == Qt.CheckState.Checked:
                add.append(box.text())
            elif (
                state == Qt.CheckState.Unchecked
                and self._counts.get(box.text(), 0) > 0
            ):
                # снимаем только если тег был хоть у кого из выделенных —
                # иначе лишняя запись в photo_tags создавалась бы «вхолостую»
                remove.append(box.text())
        if add or remove:
            self._catalog.apply_tags(self._paths, add=add, remove=remove)


class TagManagerDialog(QDialog):
    """Менеджер тегов: создание, переименование и удаление тегов."""

    tagsChanged = Signal()

    def __init__(self, catalog: Catalog, parent=None):
        super().__init__(parent)
        self._catalog = catalog
        self.setWindowTitle(t('ui_24ad0b8082c9', "Менеджер тегов"))
        self.resize(500, 440)
        self.setMinimumSize(400, 360)
        self.setStyleSheet(theme.build_dialog_qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)

        info = QLabel(t('ui_4f4d7781b721', "Теги библиотеки и количество помеченных ими фотографий."))
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {theme.current()['muted']};")
        root.addWidget(info)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([t("tag_column", "Тег"), t("photos_column", "Фото")])
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.tree.setRootIsDecorated(False)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.currentItemChanged.connect(self._update_buttons)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        root.addWidget(self.tree, 1)
        root.addStretch(1)

        btns_row = QHBoxLayout()
        btns_row.setContentsMargins(0, 8, 0, 0)
        btns_row.setSpacing(6)
        self._add_btn = QPushButton(t('ui_d6c205bc5034', "Добавить…"))
        self._add_btn.clicked.connect(self._on_add)
        btns_row.addWidget(self._add_btn)
        self._rename_btn = QPushButton(t('ui_abd2de88a5bd', "Переименовать…"))
        self._rename_btn.clicked.connect(self._on_rename)
        btns_row.addWidget(self._rename_btn)
        self._color_btn = QPushButton(t("tag_color_action", "Цвет…"))
        self._color_btn.clicked.connect(self._on_set_color)
        btns_row.addWidget(self._color_btn)
        self._delete_btn = QPushButton(t('ui_86ea33aef5e9', "Удалить"))
        self._delete_btn.clicked.connect(self._on_delete)
        btns_row.addWidget(self._delete_btn)
        btns_row.addStretch(1)
        root.addLayout(btns_row)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 8, 0, 0)
        bottom.addStretch(1)
        close_btn = QPushButton(t('ui_398c7d4f7b0d', "Готово"))
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        self._reload()
        self._update_buttons()

    def _reload(self, select_name=None):
        self.tree.blockSignals(True)
        self.tree.clear()
        all_tags = self._catalog.list_tags()
        set_custom_tag_colors(self._catalog.colors_for_tags([n for n, _ in all_tags]))
        for name, count in all_tags:
            item = QTreeWidgetItem([name, str(count)])
            item.setData(0, Qt.ItemDataRole.UserRole, name)
            item.setIcon(0, tag_label_icon(name))
            self.tree.addTopLevelItem(item)
            if select_name and name == select_name:
                self.tree.setCurrentItem(item)
        self.tree.blockSignals(False)
        self._update_buttons()

    def _selected_tags(self):
        tags = []
        for it in self.tree.selectedItems():
            tag = it.data(0, Qt.ItemDataRole.UserRole)
            if tag:
                tags.append(tag)
        if not tags:
            cur = self.tree.currentItem()
            if cur is not None:
                tag = cur.data(0, Qt.ItemDataRole.UserRole)
                if tag:
                    tags = [tag]
        return tags

    def _update_buttons(self):
        sel = self._selected_tags()
        self._rename_btn.setEnabled(len(sel) == 1)
        self._color_btn.setEnabled(len(sel) == 1)
        self._delete_btn.setEnabled(len(sel) >= 1)

    def _on_add(self):
        dlg = _NameDialog("Новый тег", "Имя нового тега:", parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.name():
            # add_tag возвращает каноническое имя: при вводе «отпуск» при
            # существующем «Отпуск» выбирать нужно существующий тег
            real = self._catalog.add_tag(dlg.name())
            self.tagsChanged.emit()
            self._reload(select_name=real or dlg.name())

    def _on_rename(self):
        tags = self._selected_tags()
        if len(tags) != 1:
            return
        old = tags[0]
        dlg = _NameDialog("Переименовать тег", "Новое имя тега:", initial=old, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.name() and dlg.name() != old:
            # при слиянии rename_tag возвращает имя существующего тега
            real = self._catalog.rename_tag(old, dlg.name())
            self.tagsChanged.emit()
            self._reload(select_name=real or dlg.name())

    def _on_set_color(self):
        tags = self._selected_tags()
        if len(tags) != 1:
            return
        tag = tags[0]
        color = QColorDialog.getColor(tag_color(tag), self, t("tag_color_action", "Цвет…"))
        if not color.isValid():
            return
        self._catalog.set_tag_color(tag, color.name())
        self._reload(select_name=tag)
        self.tagsChanged.emit()

    def _on_delete(self):
        tags = self._selected_tags()
        if not tags:
            return
        if len(tags) == 1:
            text = f"Удалить тег «{tags[0]}»? Назначения будут сняты."
        else:
            text = f"Удалить теги ({len(tags)})? Назначения будут сняты."
        answer = QMessageBox.question(
            self,
            t('ui_e4aaf986b037', "Удалить тег"),
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        for tag in tags:
            self._catalog.delete_tag(tag)
        self.tagsChanged.emit()
        self._reload()
