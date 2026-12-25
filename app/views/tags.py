"""Панель тегов и диалог назначения тегов (Picasa-подобные «Ключевые слова»)."""

import logging
import zlib

from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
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


class _TagRow(QWidget):
    """Карточка-строка тега: цветной ярлык + кастомный чекбокс.

    Рисует мягкую подложку, которая меняется при наведении и при выборе,
    чтобы список выглядел как современные карточки, а не системные чекбоксы.
    """

    def __init__(self, box: "_TagCheckBox"):
        super().__init__()
        self._box = box
        self._hover = False
        self.setObjectName("tagRow")
        self.setMinimumHeight(38)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 4, 10, 4)
        lay.setSpacing(8)

        chip = QLabel()
        chip.setPixmap(tag_label_icon(box.text()).pixmap(18, 18))
        chip.setFixedSize(22, 22)
        chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chip.setStyleSheet("background: transparent; border: none;")
        chip.setToolTip(t('ui_d71b1dff8ff4', "Цвет тега"))
        lay.addWidget(chip)
        lay.addWidget(box, 1)
        self._chip = chip
        for w in (self, box, chip):
            w.installEventFilter(self)
        box.stateChanged.connect(self._on_state_changed)

    def _on_state_changed(self, *_args):
        self.update()

    def _inside(self) -> bool:
        return self.rect().contains(self.mapFromGlobal(QCursor.pos()))

    def _refresh_hover(self):
        hover = self._inside()
        if hover != self._hover:
            self._hover = hover
            self.update()

    def eventFilter(self, obj, event):
        et = event.type()
        if et in (QEvent.Type.Enter, QEvent.Type.HoverEnter):
            if not self._hover:
                self._hover = True
                self.update()
        elif et in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
            self._refresh_hover()
        return super().eventFilter(obj, event)

    def enterEvent(self, event):  # noqa: N802
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):  # noqa: N802
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):  # noqa: N802
        pal = theme.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 9, 9)
        state = self._box.checkState()
        if state == Qt.CheckState.Checked:
            fill = QColor(pal["accent"])
            fill.setAlpha(54 if self._hover else 38)
            border = QColor(pal["accent"])
            border.setAlpha(175 if self._hover else 135)
        elif state == Qt.CheckState.PartiallyChecked:
            fill = QColor(pal["accent"])
            fill.setAlpha(28 if self._hover else 18)
            border = QColor(pal["accent"])
            border.setAlpha(110 if self._hover else 75)
        else:
            fill = QColor(pal["btn_hover"] if self._hover else pal["btn_bg"])
            border = QColor(pal["btn_border"])
        p.fillPath(path, fill)
        p.setPen(QPen(border, 1.0))
        p.drawPath(path)
        p.end()


def _tag_row_widget(box: "_TagCheckBox") -> QWidget:
    """Строка тега: цветной ярлык отдельно от чекбокса, чтобы не накладываться."""
    return _TagRow(box)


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
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QCheckBox { background: transparent; border: none; }")

    def sizeHint(self):  # noqa: N802
        fm = self.fontMetrics()
        return QSize(fm.horizontalAdvance(self.text()) + 48, 30)

    def paintEvent(self, event):  # noqa: N802
        pal = theme.current()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        h = float(self.height())
        size = 18.0
        x = 2.0
        y = max(0.0, (h - size) / 2.0)
        box = QRectF(x, y, size, size)
        path = QPainterPath()
        path.addRoundedRect(box, 5, 5)
        state = self.checkState()

        if state == Qt.CheckState.Checked:
            accent = QColor(pal["accent"])
            p.fillPath(path, accent)
            if self.hasFocus():
                focus = QPainterPath()
                focus.addRoundedRect(box.adjusted(-3, -3, 3, 3), 7, 7)
                fc = QColor(accent)
                fc.setAlpha(120)
                p.setPen(QPen(fc, 1.2))
                p.drawPath(focus)
            p.setPen(
                QPen(
                    QColor(pal["accent_dark"]),
                    2.2,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                    Qt.PenJoinStyle.RoundJoin,
                )
            )
            p.drawLine(
                QPointF(box.left() + 4.4, box.center().y() + 0.2),
                QPointF(box.left() + 7.5, box.bottom() - 4.6),
            )
            p.drawLine(
                QPointF(box.left() + 7.5, box.bottom() - 4.6),
                QPointF(box.right() - 4.0, box.top() + 4.8),
            )
        elif state == Qt.CheckState.PartiallyChecked:
            accent = QColor(pal["accent"])
            fill = QColor(accent)
            fill.setAlpha(48)
            p.fillPath(path, fill)
            if self.hasFocus():
                focus = QPainterPath()
                focus.addRoundedRect(box.adjusted(-3, -3, 3, 3), 7, 7)
                fc = QColor(accent)
                fc.setAlpha(120)
                p.setPen(QPen(fc, 1.2))
                p.drawPath(focus)
            p.setPen(QPen(accent, 1.4))
            p.drawPath(path)
            p.setPen(
                QPen(
                    accent,
                    2.1,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                )
            )
            p.drawLine(
                QPointF(box.left() + 4.6, box.center().y()),
                QPointF(box.right() - 4.6, box.center().y()),
            )
        else:
            if self.hasFocus():
                focus = QPainterPath()
                focus.addRoundedRect(box.adjusted(-3, -3, 3, 3), 7, 7)
                fc = QColor(pal["accent"])
                fc.setAlpha(120)
                p.setPen(QPen(fc, 1.2))
                p.drawPath(focus)
            p.fillPath(path, QColor(pal["panel_bg"]))
            p.setPen(QPen(QColor(pal["muted"]), 1.4))
            p.drawPath(path)

        text_rect = QRectF(
            box.right() + 10.0, 0.0, max(0.0, self.width() - box.right() - 10.0), h
        )
        if not self.isEnabled():
            color = QColor(pal["disabled"])
        elif state != Qt.CheckState.Unchecked:
            color = QColor(pal["text_bright"])
        else:
            color = QColor(pal["text"])
        p.setPen(color)
        font = QFont(self.font())
        if state != Qt.CheckState.Unchecked:
            font.setWeight(QFont.Weight.DemiBold)
        p.setFont(font)
        fm = p.fontMetrics()
        elided = fm.elidedText(
            self.text(), Qt.TextElideMode.ElideRight, int(text_rect.width())
        )
        p.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            elided,
        )
        p.end()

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
        pal = theme.current()
        accent = QColor(pal["accent"])
        accent_hover = accent.lighter(112).name()
        accent_pressed = accent.darker(112).name()
        extra_qss = f"""
QDialog {{ background: {pal["window"]}; }}
QLabel#tagsCountPill {{
    background: {pal["panel_bg"]};
    color: {pal["muted"]};
    border: 1px solid {pal["border"]};
    border-radius: 11px;
    padding: 4px 10px;
}}
QLineEdit {{
    background: {pal["card_bg"]};
    color: {pal["text_bright"]};
    border: 1px solid {pal["btn_border"]};
    border-radius: 9px;
    padding: 8px 12px;
    min-height: 20px;
    selection-background-color: {pal["accent"]};
    selection-color: {pal["accent_dark"]};
}}
QLineEdit:focus {{ border: 1px solid {pal["accent"]}; }}
QScrollArea#tagScroll {{
    background: {pal["card_bg"]};
    border: 1px solid {pal["border"]};
    border-radius: 12px;
}}
QScrollArea#tagScroll > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 4px 2px 4px 2px;
}}
QScrollBar::handle:vertical {{
    background: {pal["check_hover"]};
    min-height: 28px;
    border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{ background: {pal["accent"]}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QPushButton#tagPrimaryButton {{
    background: {pal["accent"]};
    color: {pal["accent_dark"]};
    border: none;
    border-radius: 9px;
    padding: 8px 18px;
    font-weight: 600;
    min-height: 20px;
}}
QPushButton#tagPrimaryButton:hover {{ background: {accent_hover}; }}
QPushButton#tagPrimaryButton:pressed {{ background: {accent_pressed}; }}
QPushButton#tagSecondaryButton {{
    background: transparent;
    color: {pal["text"]};
    border: 1px solid {pal["btn_border"]};
    border-radius: 9px;
    padding: 8px 20px;
    min-height: 20px;
    min-width: 64px;
}}
QPushButton#tagSecondaryButton:hover {{ background: {pal["btn_hover"]}; }}
QLabel#tagEmptyHint {{ color: {pal["muted"]}; padding: 28px 12px; }}
"""
        self.setStyleSheet(theme.build_dialog_qss() + extra_qss)
        self.resize(560, 420)
        self.setMinimumSize(500, 360)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head = QLabel(t("selected_photos", "Фотографий выделено: {}").format(len(self._paths)))
        head.setObjectName("tagsCountPill")
        head_row.addWidget(head)
        head_row.addStretch(1)
        root.addLayout(head_row)

        # поле нового тега
        new_row = QHBoxLayout()
        new_row.setSpacing(8)
        self._new_edit = QLineEdit()
        self._new_edit.setPlaceholderText(t('ui_2731b88613cb', "Новый тег…"))
        self._new_edit.setClearButtonEnabled(True)
        new_row.addWidget(self._new_edit, 1)
        add_btn = QPushButton(t('ui_559a87f7cc13', "Добавить"))
        add_btn.setObjectName("tagPrimaryButton")
        add_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        add_btn.clicked.connect(self._on_add_new)
        new_row.addWidget(add_btn)
        root.addLayout(new_row)

        # чек-список существующих тегов: две колонки, остальное — прокруткой
        counts = catalog.tag_counts_for(self._paths)
        self._counts = counts
        self._checks: list[_TagCheckBox] = []
        self._empty_hint: QLabel | None = None
        tags = [name for name, _n in catalog.list_tags()]
        set_custom_tag_colors(catalog.colors_for_tags(tags))
        scroll = QScrollArea()
        scroll.setObjectName("tagScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        container = QWidget()
        grid = QGridLayout(container)
        grid.setContentsMargins(10, 10, 10, 10)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        scroll.setWidget(container)
        scroll.setMinimumHeight(180)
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
            hint.setObjectName("tagEmptyHint")
            hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._empty_hint = hint
            grid.addWidget(hint, 0, 0, 1, 2)
            grid.setRowStretch(1, 1)
        root.addWidget(scroll, 1)

        btns = QHBoxLayout()
        btns.setContentsMargins(0, 4, 0, 0)
        btns.setSpacing(8)
        btns.addStretch(1)
        cancel = QPushButton(t('ui_0ec753be8df9', "Отмена"))
        cancel.setObjectName("tagSecondaryButton")
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setObjectName("tagPrimaryButton")
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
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
        if getattr(self, "_empty_hint", None) is not None:
            self._tag_grid.removeWidget(self._empty_hint)
            self._empty_hint.deleteLater()
            self._empty_hint = None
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
