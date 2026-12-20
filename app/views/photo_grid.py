import logging

from PySide6.QtCore import (
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QDrag, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QListView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

from app import theme
from app.models import ROW_HEADER, ROW_PHOTO, ROW_SPACER, PhotoListModel

logger = logging.getLogger(__name__)

SPACING = 12
PAD = 8
TEXT_ZONE = 66  # зона текста под снимком: имя + 2 строки метаданных
HEADER_H = 46  # высота полноширинного заголовка папки
HEADER_NAME_PX = 17  # кегль имени папки в заголовке
SPACER_H = 28  # высота пустой строки-разделителя между секциями

CARD_SIZES = {
    "small": (120, 148),
    "medium": (180, 208),
    "large": (260, 292),
    "huge": (360, 400),
}

# Предел стороны генерируемой миниатюры; общий для ленты и результатов поиска
# дубликатов, чтобы меню «Размер эскизов» действовало одинаково в обоих видах.
THUMB_SIZES_PX = {"small": 128, "medium": 256, "large": 400, "huge": 512}


def thumb_size_px(key: str) -> int:
    return THUMB_SIZES_PX.get(key, THUMB_SIZES_PX["medium"])


def tag_pill_ink(color: QColor) -> QColor:
    """Контрастный цвет текста для пилюли тега.

    Поверх полупрозрачной цветной подложки тёмный текст читается только на
    светлых оттенках; для тёмных (синий, фиолетовый) берём белый.
    """
    lightness = (0.299 * color.red() + 0.587 * color.green() + 0.114 * color.blue()) / 255
    return QColor(12, 16, 20) if lightness > 0.55 else QColor(245, 248, 252)


def draw_tag_pill(
    painter: QPainter,
    rect: QRectF,
    label: str,
    color: QColor,
    font: QFont,
) -> None:
    """Пилюля тега: заметное полупрозрачное «стекло» поверх миниатюры.

    Раньше alpha=200 выглядело как сплошная заливка, особенно на светлых
    фото. Теперь слой сильно прозрачный, плюс мягкий блик сверху и тёмная
    обводка — край читается на любом фоне, а цвет тега остаётся узнаваемым.
    """
    radius = rect.height() / 2
    pill = QPainterPath()
    pill.addRoundedRect(rect, radius, radius)

    # Тёнь под пилюлей: отделяет её от пёстрой миниатюры.
    shadow = QPainterPath()
    shadow.addRoundedRect(rect.translated(0, 1), radius, radius)
    painter.fillPath(shadow, QBrush(QColor(0, 0, 0, 90)))

    base = QColor(color)
    base.setAlpha(120)
    painter.fillPath(pill, QBrush(base))

    # Верхняя половина — лёгкий белый блик (glass highlight).
    highlight = QPainterPath()
    highlight.addRoundedRect(
        QRectF(rect.x() + 1, rect.y() + 1, rect.width() - 2, rect.height() / 2),
        radius / 2, radius / 2,
    )
    glass = QColor(255, 255, 255, 55)
    painter.fillPath(highlight, QBrush(glass))

    rim = QColor(color)
    rim = rim.darker(160)
    rim.setAlpha(200)
    painter.setPen(QPen(rim, 1.2))
    painter.drawPath(pill)

    painter.setPen(QPen(tag_pill_ink(color)))
    painter.setFont(font)
    painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), label)


def overlay_metrics(size_key: str) -> dict[str, int]:
    """Размеры меток на карточке: large — как раньше, medium — компактнее."""
    if size_key == "medium":
        return {"tag_h": 15, "tag_font": 9, "tag_pad": 10,
                "rate_w": 33, "rate_h": 17, "rate_font": 10}
    return {"tag_h": 18, "tag_font": 10, "tag_pad": 12,
            "rate_w": 38, "rate_h": 20, "rate_font": 11}


def card_content_size(size_key: str) -> QSize:
    """Размер карточки фото (без внутренних отступов сетки)."""
    _, w = CARD_SIZES[size_key]
    h = CARD_SIZES[size_key][0] + TEXT_ZONE + PAD * 2
    return QSize(w, h)


SCALED_CACHE_MAX = 600  # уменьшенных миниатюр в памяти делегата


class CardDelegate(QStyledItemDelegate):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._card_key = "medium"
        # row -> QRectF заголовка в координатах viewport (для клика «открыть»)
        self._header_rects: dict[int, QRectF] = {}

    def setCardSize(self, size_key: str):
        if self._card_key != size_key:
            self._card_key = size_key
        # hit-test-прямоугольники заголовков рассчитываются в paint() под
        # старый размер карточек; после смены размера они указывают уже на
        # другое содержимое и клик по фото открывал бы проводник.
        self._header_rects.clear()

    def _viewport_width(self) -> int:
        view = self.parent()
        if isinstance(view, QAbstractItemView):
            return max(view.viewport().width(), 200)
        return 800

    def headerHit(self, row: int, pos) -> bool:
        """True, если точка pos (координаты viewport) попала в полосу заголовка."""
        hr = self._header_rects.get(row)
        return hr is not None and hr.contains(pos)

    # ------------------------------------------------------------------ размер
    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        kind = index.data(PhotoListModel.RowKindRole)
        if kind == ROW_HEADER:
            return QSize(self._viewport_width(), HEADER_H + SPACING)
        if kind == ROW_SPACER:
            return QSize(self._viewport_width(), SPACER_H)
        card = card_content_size(self._card_key)
        return QSize(card.width() + SPACING, card.height() + SPACING)

    # --------------------------------------------------------------- отрисовка
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex):
        kind = index.data(PhotoListModel.RowKindRole)
        if kind == ROW_SPACER:
            self._paint_spacer(painter, option)
            return
        if kind == ROW_HEADER:
            self._paint_header(painter, option, index)
            return
        self._paint_card(painter, option, index)

    def _paint_spacer(self, painter: QPainter, option: QStyleOptionViewItem):
        # тонкая разделительная линия по центру пустой строки
        painter.save()
        r = option.rect
        y = r.center().y()
        pen = QPen(theme.color("spacer"), 1)
        painter.setPen(pen)
        painter.drawLine(int(r.left() + 8), int(y), int(r.right() - 8), int(y))
        painter.restore()

    def _paint_header(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex):
        section = index.data(PhotoListModel.SectionRole) or {}
        painter.save()
        r = option.rect
        header = QRectF(r.left(), r.top(), r.width(), HEADER_H)

        # подложка заголовка
        painter.fillRect(header, theme.color("header_bg"))

        # иконка «открыть в проводнике» справа
        style = QApplication.style()
        open_pm = style.standardIcon(QStyle.StandardPixmap.SP_DirOpenIcon).pixmap(18, 18)
        open_x = int(header.right() - 22)
        iy = int(header.y() + (HEADER_H - 18) / 2)
        painter.drawPixmap(open_x, iy, open_pm)

        # запомнить область заголовка для hit-testа кликов (viewport-координаты)
        self._header_rects[index.row()] = header

        name = section.get("name") or ""
        count = section.get("count", 0)
        text_x = int(header.x()) + 14
        text_w = open_x - text_x - 8
        if text_w < 40:
            text_w = 40

        f = QFont(painter.font())
        f.setPixelSize(HEADER_NAME_PX)
        f.setBold(True)
        painter.setFont(f)
        label = f"{name}  ({count})" if count else name
        elided = painter.fontMetrics().elidedText(
            label, Qt.TextElideMode.ElideMiddle, int(text_w)
        )
        painter.setPen(theme.color("text_bright"))
        painter.drawText(
            text_x,
            int(header.y()),
            int(text_w),
            HEADER_H,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )
        painter.restore()

    def _ensure_thumb_async(self, index: QModelIndex):
        """Дозапросить эскиз для карточки без картинки.

        Пиксель-мап мог быть вытеснен из кеша модели по лимиту памяти —
        прямо во время paint данные менять нельзя, поэтому запрос
        откладывается на следующий цикл событий.
        """
        model = index.model()
        row = index.row()

        def fire(m=model, r=row):
            try:
                m.ensureThumb(r)
            except RuntimeError:
                pass  # модель удалена к моменту срабатывания таймера

        QTimer.singleShot(0, fire)

    def _scaled_for(self, pm: QPixmap, size: QSize, photo_path: str | None = None) -> QPixmap:
        """Масштабирование через единый ThumbnailManager (ключ — путь фото)."""
        parent = self.parent()
        model = parent.model() if hasattr(parent, "model") else None
        tm = getattr(model, "thumb_cache", None)
        if tm is not None and photo_path:
            return tm.get_scaled(photo_path, size, pm)
        return pm.scaled(
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    def _paint_card(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex):
        pm: QPixmap | None = index.data(PhotoListModel.PixmapRole)
        if pm is None:
            self._ensure_thumb_async(index)
        name: str = index.data(int(Qt.ItemDataRole.DisplayRole)) or ""
        spec: str = index.data(PhotoListModel.SpecRole) or ""
        date: str = index.data(PhotoListModel.DateRole) or ""

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect.adjusted(
            SPACING // 2, SPACING // 2, -SPACING // 2, -SPACING // 2
        )

        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)

        path = QPainterPath()
        path.addRoundedRect(QRectF(rect), 10, 10)
        if selected:
            bg = theme.color("card_sel")
        elif hovered:
            bg = theme.color("card_hover")
        else:
            bg = theme.color("card_bg")
        painter.fillPath(path, bg)
        if selected:
            painter.setPen(QPen(theme.color("accent"), 3))
        else:
            painter.setPen(QPen(theme.color("card_border"), 1))
        painter.drawPath(path)

        img_box = rect.adjusted(PAD, PAD, -PAD, -(TEXT_ZONE - 6))
        if pm is not None and not pm.isNull():
            photo_path = index.data(PhotoListModel.PathRole) or ""
            scaled = self._scaled_for(pm, img_box.size(), photo_path)
            x = img_box.x() + (img_box.width() - scaled.width()) / 2
            y = img_box.y() + (img_box.height() - scaled.height()) / 2
            painter.drawPixmap(int(x), int(y), scaled)
        else:
            ph = QPainterPath()
            ph.addRoundedRect(QRectF(img_box), 6, 6)
            painter.fillPath(ph, theme.color("card_placeholder"))

        metrics = overlay_metrics(getattr(index.model(), "overlay_size", "large"))
        tags = index.data(PhotoListModel.TagsRole) or []
        if tags:
            # теги видны прямо на карточке в режиме «Теги»: до трёх цветных
            # ярлыков поверх нижней части миниатюры.
            tag_font = QFont(option.font)
            tag_font.setPixelSize(metrics["tag_font"])
            tag_font.setBold(True)
            painter.setFont(tag_font)
            fm = painter.fontMetrics()
            x = img_box.x() + 4
            y = img_box.bottom() - metrics["tag_h"] - 4
            from app.views.tags import tag_color
            for tag in list(tags)[:3]:
                label = tag if len(tag) <= 14 else tag[:13] + "…"
                tw = min(img_box.width() - 8, fm.horizontalAdvance(label) + metrics["tag_pad"])
                if x + tw > img_box.right() - 4:
                    break
                draw_tag_pill(
                    painter,
                    QRectF(x, y, tw, metrics["tag_h"]),
                    label,
                    tag_color(str(tag)),
                    tag_font,
                )
                x += tw + 4

        rating = int(index.data(PhotoListModel.RatingRole) or 0)
        if rating > 0:
            # Оценка: заметный бейдж слева вверху миниатюры.
            rb = QPainterPath()
            rb.addRoundedRect(
                QRectF(img_box.x() + 4, img_box.y() + 4, metrics["rate_w"], metrics["rate_h"]),
                metrics["rate_h"] / 2, metrics["rate_h"] / 2,
            )
            painter.fillPath(rb, QBrush(QColor("#ffc857")))
            painter.setPen(QColor(12, 16, 20))
            badge_font = QFont(option.font)
            badge_font.setPixelSize(metrics["rate_font"])
            badge_font.setBold(True)
            painter.setFont(badge_font)
            painter.drawText(int(img_box.x() + 4), int(img_box.y() + 4),
                             metrics["rate_w"], metrics["rate_h"],
                             int(Qt.AlignmentFlag.AlignCenter), f"★{rating}")

        if index.data(PhotoListModel.CrossFolderRole):
            # дубль из другой папки: заметный значок в углу миниатюры
            chip = 20
            cx = img_box.x() + PAD - 3
            cy = img_box.y() + PAD - 3
            path_chip = QPainterPath()
            path_chip.addRoundedRect(QRectF(cx, cy, chip, chip), 5, 5)
            painter.fillPath(path_chip, QBrush(theme.color("accent")))
            painter.setPen(QPen(theme.color("accent_dark"), 1))
            font_chip = QFont(option.font)
            font_chip.setPixelSize(13)
            font_chip.setBold(True)
            painter.setFont(font_chip)
            painter.drawText(
                int(cx), int(cy), chip, chip,
                int(Qt.AlignmentFlag.AlignCenter), "↔",
            )

        if selected:
            badge = 26
            bx = rect.right() - badge - PAD + 2
            by = rect.y() + PAD - 2
            painter.setBrush(theme.color("accent"))
            painter.setPen(QPen(theme.color("accent_dark"), 2))
            painter.drawEllipse(int(bx), int(by), badge, badge)
            painter.setPen(QPen(theme.color("accent_dark"), 2.4))
            check = QPainterPath()
            cx = bx + badge / 2
            cy = by + badge / 2
            check.moveTo(cx - 5.5, cy)
            check.lineTo(cx - 1.5, cy + 4.5)
            check.lineTo(cx + 6, cy - 4.5)
            painter.drawPath(check)

        text_x = rect.x() + PAD
        text_w = rect.width() - PAD * 2
        name_font = QFont(option.font)
        name_font.setPixelSize(12)
        painter.setFont(name_font)
        painter.setPen(theme.color("text_bright"))
        elided = painter.fontMetrics().elidedText(
            name, Qt.TextElideMode.ElideMiddle, int(text_w)
        )
        name_y = rect.bottom() - TEXT_ZONE + 5
        painter.drawText(
            int(text_x), int(name_y), int(text_w), 18,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided
        )

        meta_font = QFont(option.font)
        meta_font.setPixelSize(11)
        painter.setFont(meta_font)
        painter.setPen(theme.color("muted"))
        # строка 1: разрешение + размер файла
        if spec:
            elided_spec = painter.fontMetrics().elidedText(
                spec, Qt.TextElideMode.ElideRight, int(text_w)
            )
            painter.drawText(
                int(text_x), int(name_y + 20), int(text_w), 15,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided_spec,
            )
        # строка 2: метка времени
        if date:
            elided_date = painter.fontMetrics().elidedText(
                date, Qt.TextElideMode.ElideRight, int(text_w)
            )
            painter.drawText(
                int(text_x), int(name_y + 36), int(text_w), 15,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided_date,
            )
        painter.restore()


class PhotoGridView(QListView):
    openRequested = Signal(int)  # row index
    sectionOpenRequested = Signal(str)  # открыть папку-секцию в проводнике
    # дроп карточек на ленту: (пути файлов, папка целевой секции).
    # Включается setSectionDropEnabled(True) на экране дубликатов; в остальных
    # местах (библиотека) дропы отвергаются, как раньше.
    sectionDropRequested = Signal(list, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._delegate = CardDelegate(self)
        self.setItemDelegate(self._delegate)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setMovement(QListView.Movement.Static)
        # непостоянные размеры: заголовки/разделители на всю ширину, фото — карточки
        self.setUniformItemSizes(False)
        self.setGridSize(QSize())  # раскладка по sizeHint делегата
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        # нативный rubber band Qt включён в IconMode по умолчанию
        # (isSelectionRectVisible=True) — отключаем: рамочного выделения
        # мышью нет (мультиселект только Ctrl/Shift), иначе протяжка с пустого
        # места рисует прямоугольник
        self.setSelectionRectVisible(False)
        self.setWordWrap(False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSpacing(0)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragEnabled(True)
        # DragDrop: карточки тянутся из ленты (startDrag), и лента принимает
        # дропы — перекидывание карточки в другую папку-секцию
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDropIndicatorShown(True)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.viewport().setMouseTracking(True)
        self.viewport().installEventFilter(self)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(300)
        self._hover_timer.timeout.connect(self._on_hover_prefetch)
        self._section_drop_enabled = False
        # опорная точка для Shift-диапазона (номер строки модели)
        self._selection_anchor: int | None = None
        # состояние отложенного клика / перетаскивания
        self._press_row: int | None = None
        self._press_pos = QPoint()
        self._press_moved: bool = False
        self._press_handled: bool = False  # выделение уже решено на press

    def setCardSize(self, size_key: str):
        self._delegate.setCardSize(size_key)
        # QListView кэширует sizeHint строк: без layoutChanged карточки
        # остаются прежнего размера даже после смены размера эскизов.
        model = self.model()
        if model is not None:
            model.layoutChanged.emit()
        self.doItemsLayout()
        self.updateGeometry()

    # ------------------------------------------------------------- перетаскивание
    def startDrag(self, actions):
        model = self.model()
        sel = self.selectionModel()
        photo_indexes = [
            i for i in sel.selectedIndexes()
            if i.data(PhotoListModel.RowKindRole) == ROW_PHOTO
        ]
        if not photo_indexes:
            logger.debug("startDrag: no photo indexes selected")
            return
        drag = QDrag(self)
        mime_data = model.mimeData(photo_indexes)
        drag.setMimeData(mime_data)
        # превью перетаскивания — миниатюра первого выделенного файла
        pm = model.data(photo_indexes[0], PhotoListModel.PixmapRole)
        if pm is not None and not pm.isNull():
            drag.setPixmap(
                pm.scaled(
                    48, 48,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction)

    # ------------------------------------------------------------------- дроп
    def setSectionDropEnabled(self, enabled: bool):
        """Разрешить приём дропов файлов на ленту (перекидывание между секциями)."""
        self._section_drop_enabled = bool(enabled)

    def _drop_section_folder(self, pos: QPoint) -> str | None:
        """Папка секции под точкой pos (координаты viewport)."""
        model = self.model()
        if not isinstance(model, PhotoListModel):
            return None
        index = self.indexAt(pos)
        row = index.row() if index.isValid() else -1
        if row < 0:
            # пустое место: целевая секция — ближайшая к концу ленты
            row = model.rowCount() - 1
        if row < 0:
            return None
        return model.section_folder_for_row(row)

    def dragEnterEvent(self, event):  # noqa: N802
        if self._section_drop_enabled and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):  # noqa: N802
        if self._section_drop_enabled and event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802
        if not (self._section_drop_enabled and event.mimeData().hasUrls()):
            event.ignore()
            return
        paths = [
            u.toLocalFile()
            for u in event.mimeData().urls()
            if u.isLocalFile() and u.toLocalFile()
        ]
        if not paths:
            event.ignore()
            return
        target = self._drop_section_folder(event.position().toPoint())
        if not target:
            event.ignore()
            return
        event.acceptProposedAction()
        self.sectionDropRequested.emit(paths, target)

    def eventFilter(self, obj, event):  # noqa: N802
        """Перехват событий на viewport — Qt иногда не вызывает dragEnterEvent
        на самом виджете при внутреннем драге (startDrag из этого же view)."""
        if obj is self.viewport():
            # Когда перетаскивание в секции выключено, событие должно дойти
            # до главного окна — иначе MainWindow не сможет принять папку,
            # брошенную в сетку (подсказка на пустой странице обещает это).
            if not self._section_drop_enabled:
                return super().eventFilter(obj, event)
            if event.type() == event.Type.DragEnter:
                self.dragEnterEvent(event)
                return True
            if event.type() == event.Type.DragMove:
                self.dragMoveEvent(event)
                return True
            if event.type() == event.Type.Drop:
                self.dropEvent(event)
                return True
            if event.type() == event.Type.MouseMove:
                self._hover_timer.start()
        return super().eventFilter(obj, event)

    def _on_hover_prefetch(self):
        """T1.10: догрузить миниатюры видимых карточек и одного ряда ниже."""
        model = self.model()
        if model is None or not hasattr(model, "photoAt"):
            return
        rect = self.viewport().rect()
        if rect.isEmpty():
            return
        first = self.indexAt(rect.topLeft())
        if not first.isValid():
            first = self.indexAt(rect.center())
        if not first.isValid():
            return
        bottom = rect.bottom() + max(64, rect.height() // 3)
        photos: list[dict] = []
        row = first.row()
        total = model.rowCount()
        while row < total:
            cell = self.visualRect(model.index(row, 0))
            if cell.isValid() and cell.top() > bottom:
                break
            if cell.isValid() and cell.intersects(self.viewport().rect()):
                photo = model.photoAt(row)
                if photo:
                    photos.append(photo)
            row += 1
        # за кадром request_thumbs убирает уже загруженные/isolated записи
        model.request_thumbs(photos)

    # -------------------------------------------------------------------- клики
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            index = self.indexAt(event.position().toPoint())
            if not index.isValid():
                # клик по пустому месту → снять выделение
                self.clearSelection()
                self.setCurrentIndex(QModelIndex())
                event.accept()
                return
            kind = index.data(PhotoListModel.RowKindRole)
            if kind == ROW_HEADER:
                # клик по заголовку папки → открыть в проводнике
                if self._delegate.headerHit(index.row(), event.position().toPoint()):
                    path = index.data(PhotoListModel.SectionRole).get("path")
                    if path:
                        self.sectionOpenRequested.emit(path)
                event.accept()
                return
            if kind == ROW_PHOTO:
                mods = event.modifiers()
                if mods & Qt.KeyboardModifier.ShiftModifier:
                    # диапазон от опорной точки (выделение не сбрасываем)
                    anchor = self._selection_anchor
                    if anchor is None:
                        anchor = index.row()
                    self._select_range(anchor, index.row())
                    self._set_current(index)
                    self._press_row = index.row()
                    self._press_pos = event.position().toPoint()
                    self._press_moved = False
                    self._press_handled = True  # выделение решено на press
                    event.accept()
                    return
                if mods & Qt.KeyboardModifier.ControlModifier:
                    # Ctrl+клик — переключить выделение одного файла
                    sel = self.selectionModel()
                    sel.select(
                        index,
                        (QItemSelectionModel.SelectionFlag.Deselect
                         if sel.isSelected(index)
                         else QItemSelectionModel.SelectionFlag.Select)
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
                    self._set_current(index)
                    self._selection_anchor = index.row()
                    self._press_row = index.row()
                    self._press_pos = event.position().toPoint()
                    self._press_moved = False
                    self._press_handled = True  # выделение решено на press
                    event.accept()
                    return
                # одиночный клик: запомнить якорь и отложить решение до
                # mouseReleaseEvent — по отпусканию без сдвига это будет либо
                # одиночное выделение, либо снятие выделения повторным кликом;
                # при сдвиге мыши начнётся рамочное выделение (см. mouseMove)
                self._press_row = index.row()
                self._press_pos = event.position().toPoint()
                self._press_moved = False
                self._press_handled = False
                self._selection_anchor = index.row()
                event.accept()
                return
            # spacer-строка (и прочие не-фото строки): как клик по пустому
            # месту — снять выделение; в super() не отдаём, чтобы у нативного
            # обработчика Qt не было точки входа для рамочного выделения
            self.clearSelection()
            self.setCurrentIndex(QModelIndex())
            event.accept()
            return
        super().mousePressEvent(event)

    def _select_range(self, anchor_row: int, row: int):
        """Выделить непрерывный диапазон фото от опорной строки до row.

        Считает именно визуальный порядок (top-to-bottom), а не числовой
        порядок номеров строк — иначе диапазон «перескакивает» через
        header/spacer-строки и выглядит выделением от верхнего левого угла.
        """
        model = self.model()
        if not isinstance(model, PhotoListModel):
            return
        sel = self.selectionModel()
        rows = model.photoRows()
        if not rows or anchor_row not in rows or row not in rows:
            return
        lo = min(rows.index(anchor_row), rows.index(row))
        hi = max(rows.index(anchor_row), rows.index(row))
        sel.clearSelection()
        flags = (
            QItemSelectionModel.SelectionFlag.Select
            | QItemSelectionModel.SelectionFlag.Rows
        )
        for pos in rows[lo : hi + 1]:
            sel.select(model.index(pos, 0), flags)

    def mouseMoveEvent(self, event):
        # протяжка с зажатой левой кнопкой: с выделенного файла стартует
        # перетаскивание файлов; рамочное выделение мышью не используется —
        # мультиселект только через Ctrl/Shift
        if (
            event.buttons() & Qt.MouseButton.LeftButton
            and self._press_row is not None
        ):
            if not self._press_moved:
                if (event.position().toPoint() - self._press_pos).manhattanLength() >= QApplication.startDragDistance():
                    self._press_moved = True
                    pressed = self.model().index(self._press_row, 0)
                    if (
                        pressed.isValid()
                        and pressed.data(PhotoListModel.RowKindRole) == ROW_PHOTO
                        and self.selectionModel().isSelected(pressed)
                    ):
                        # тянем только уже выделенные файлы: протяжка с
                        # невыделенной карточки не меняет выделение и не
                        # начинает drag (мультиселект — только Ctrl/Shift)
                        self._selection_anchor = self._press_row
                        self.startDrag(
                            Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
                        )
                        self._press_row = None
                    event.accept()
                    return
            if self._press_moved:
                # протяжка с невыделенного файла: просто ждём отпускания
                event.accept()
                return
        if event.buttons() & Qt.MouseButton.LeftButton:
            # ЛКМ зажата, но press не по нашей строке (пустое место/спейсер):
            # в super() не отдаём — там у Qt может стартовать своё рамочное
            # выделение; просто ждём отпускания
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        pending = self._press_row
        handled = self._press_handled
        moved = self._press_moved
        self._press_row = None
        self._press_handled = False
        self._press_moved = False
        if pending is None or moved or handled:
            super().mouseReleaseEvent(event)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        model = self.model()
        index = model.index(pending, 0)
        if index.data(PhotoListModel.RowKindRole) != ROW_PHOTO:
            super().mouseReleaseEvent(event)
            return
        # клик без сдвига мыши: одиночное выделение, либо снятие выделения
        # повторным кликом по уже выделенному файлу
        sel = self.selectionModel()
        if sel.isSelected(index):
            sel.select(
                index,
                QItemSelectionModel.SelectionFlag.Deselect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        else:
            sel.select(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        self._set_current(index)
        self._selection_anchor = pending
        event.accept()
        # super() не вызываем: он сбросил бы выделение до одиночного

    def _set_current(self, index: QModelIndex):
        # NoUpdate: не затирать выделение (setCurrentIndex иначе ClearAndSelect)
        self.selectionModel().setCurrentIndex(
            index, QItemSelectionModel.SelectionFlag.NoUpdate
        )

    def mouseDoubleClickEvent(self, event):
        index = self.indexAt(event.position().toPoint())
        if index.isValid() and index.data(PhotoListModel.RowKindRole) == ROW_PHOTO:
            self.setCurrentIndex(index)
            self.openRequested.emit(index.row())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)
