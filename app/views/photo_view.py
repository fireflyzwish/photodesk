import logging
import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImageReader, QPainter, QPen, QPixmap, QTransform
from PySide6.QtWidgets import (
    QGraphicsLineItem,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
)

from app import theme

logger = logging.getLogger(__name__)

CROP_PEN_WIDTH = 2.5
# Рамка и внутренние линии одного цвета: чёрная рамка пропадала на тёмном фото.
CROP_GUIDE_COLOR = QColor(255, 255, 255, 180)
# viewport pixels: a press+release within this distance counts as a click,
# not a drag (a repeated click on the photo cancels the selection)
CROP_CLICK_THRESHOLD = 5.0


class PhotoGraphicsView(QGraphicsView):
    zoomChanged = Signal(float)
    cropApplied = Signal(QRectF)
    cropCancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._item: QGraphicsPixmapItem | None = None
        self._pixmap: QPixmap | None = None
        self._orig: QPixmap | None = None
        self._fit_mode = True
        self._flip_h = False
        self._flip_v = False
        self._crop_mode = False
        self._crop_rect_item: QGraphicsRectItem | None = None
        self._crop_grid_items: list[QGraphicsLineItem] = []
        self._crop_border_width = CROP_PEN_WIDTH
        self._crop_sections = 9
        self._crop_locked = False
        self._crop_move_start: QPointF | None = None
        self._crop_move_rect: QRectF | None = None
        self._crop_start_local: QPointF | None = None
        self._crop_local_rect: QRectF | None = None
        self._crop_full: QRectF | None = None
        self._press_pos: QPointF | None = None
        self._press_had_selection = False
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setBackgroundBrush(theme.color("viewer_bg"))
        self.setMouseTracking(True)

    def load(self, path: str, max_side: int | None = None) -> bool:
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        if max_side:
            # Декодирование сразу в уменьшенном размере: не читаем полные
            # мегапиксели в память, когда нужен только предпросмотр.
            size = reader.size()
            if size.isValid() and max(size.width(), size.height()) > 0:
                scaled = size.scaled(max_side, max_side, Qt.AspectRatioMode.KeepAspectRatio)
                reader.setScaledSize(scaled)
        image = reader.read()
        # scene.clear() удаляет и линии сетки кадрирования: без сброса списка
        # в нём остаются висячие обёртки, и exitCropMode падает на removeItem.
        self._crop_grid_items.clear()
        self._scene.clear()
        self._item = None
        self._pixmap = None
        self._orig = None
        self._flip_h = False
        self._flip_v = False
        self._crop_mode = False
        self._crop_rect_item = None
        self._crop_start_local = None
        self._crop_local_rect = None
        self._crop_move_start = None
        self._crop_move_rect = None
        self._press_pos = None
        self._press_had_selection = False
        self._crop_full = None
        if image.isNull():
            return False
        self._pixmap = QPixmap.fromImage(image)
        self._orig = self._pixmap
        self._item = QGraphicsPixmapItem(self._pixmap)
        self._item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        self._item.setTransformOriginPoint(self._item.boundingRect().center())
        self._scene.addItem(self._item)
        self._scene.setSceneRect(self._item.boundingRect())
        self._fit_mode = True
        self.fitInView(self._item, Qt.AspectRatioMode.KeepAspectRatio)
        return True

    def clear(self):
        """Очистить сцену и состояние просмотра (пустая лента)."""
        self._crop_grid_items.clear()
        self._scene.clear()
        self._item = None
        self._pixmap = None
        self._orig = None
        self._flip_h = False
        self._flip_v = False
        self._crop_mode = False
        self._crop_rect_item = None
        self._crop_start_local = None
        self._crop_local_rect = None
        self._crop_move_start = None
        self._crop_move_rect = None
        self._press_pos = None
        self._press_had_selection = False
        self._crop_full = None
        self._crop_start_local = None
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setCursor(Qt.CursorShape.ArrowCursor)

    def rotate90(self, steps: int = 1):
        if self._item is None:
            return
        self._item.setRotation(self._item.rotation() + 90 * steps)
        self._after_transform()

    def setRotation(self, degrees: float):
        if self._item is None:
            return
        self._item.setRotation(degrees)
        self._after_transform()

    def rotation(self) -> float:
        return self._item.rotation() if self._item is not None else 0.0

    def flipH(self):
        if self._item is None:
            return
        self._flip_h = not self._flip_h
        self._apply_flip()

    def flipV(self):
        if self._item is None:
            return
        self._flip_v = not self._flip_v
        self._apply_flip()

    def setFlip(self, h: bool, v: bool):
        self._flip_h = h
        self._flip_v = v
        self._apply_flip()

    def flips(self) -> tuple[bool, bool]:
        return self._flip_h, self._flip_v

    def _apply_flip(self):
        if self._item is None:
            return
        t = QTransform()
        if self._flip_h:
            t.scale(-1, 1)
        if self._flip_v:
            t.scale(1, -1)
        self._item.setTransform(t)
        self._after_transform()

    def enterCropMode(self):
        if self._item is None or self._crop_mode:
            return
        self._crop_mode = True
        self.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._crop_start_local = None
        self._crop_local_rect = None
        self._crop_move_start = None
        self._crop_move_rect = None
        self._press_pos = None
        self._press_had_selection = False

    def exitCropMode(self):
        self._crop_mode = False
        self._crop_start_local = None
        self._crop_local_rect = None
        self._crop_move_start = None
        self._crop_move_rect = None
        self._press_pos = None
        self._press_had_selection = False
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        if self._crop_rect_item is not None:
            try:
                self._scene.removeItem(self._crop_rect_item)
            except RuntimeError:
                pass
            self._crop_rect_item = None
        self._clear_crop_grid()

    def inCropMode(self) -> bool:
        return self._crop_mode

    def set_crop_locked(self, locked: bool):
        """Зафиксировать область: мышкой её нельзя сдвинуть или перерисовать."""
        self._crop_locked = bool(locked)

    def crop_locked(self) -> bool:
        return self._crop_locked

    def _move_crop_to(self, local: QPointF):
        if self._item is None or self._crop_rect_item is None:
            return
        if self._crop_move_start is None or self._crop_move_rect is None:
            return
        rect = QRectF(self._crop_move_rect)
        rect.translate(
            local.x() - self._crop_move_start.x(),
            local.y() - self._crop_move_start.y(),
        )
        rect = rect.intersected(self._item.boundingRect())
        self._crop_local_rect = rect
        self._crop_rect_item.setRect(self._item.mapToScene(rect).boundingRect())
        self._update_crop_grid()

    def set_crop_guides(self, border_width: float, sections: int):
        """Толщина рамки выделения и число внутренних секций (9 → сетка 3×3)."""
        self._crop_border_width = max(0.5, float(border_width))
        self._crop_sections = max(1, int(sections))
        if self._crop_rect_item is not None:
            pen = QPen(CROP_GUIDE_COLOR, self._crop_border_width, Qt.PenStyle.SolidLine)
            pen.setCosmetic(True)
            self._crop_rect_item.setPen(pen)
        self._update_crop_grid()

    def _clear_crop_grid(self):
        for line in self._crop_grid_items:
            # обёртка могла пережить C++-объект после scene.clear(): removeItem
            # на таком указателе бросает RuntimeError и роняет обработчик.
            try:
                if line.scene() is self._scene:
                    self._scene.removeItem(line)
            except RuntimeError:
                pass
        self._crop_grid_items.clear()

    def _update_crop_grid(self):
        self._clear_crop_grid()
        rect_item = self._crop_rect_item
        if rect_item is None:
            return
        rect = rect_item.rect()
        if rect.isEmpty():
            return
        cols = max(1, round(math.sqrt(self._crop_sections)))
        rows = max(1, math.ceil(self._crop_sections / cols))
        pen = QPen(CROP_GUIDE_COLOR, 1.0, Qt.PenStyle.DashLine)
        pen.setCosmetic(True)
        for i in range(1, cols):
            x = rect.left() + rect.width() * i / cols
            line = QGraphicsLineItem(x, rect.top(), x, rect.bottom())
            line.setPen(pen)
            line.setZValue(11)
            self._scene.addItem(line)
            self._crop_grid_items.append(line)
        for i in range(1, rows):
            y = rect.top() + rect.height() * i / rows
            line = QGraphicsLineItem(rect.left(), y, rect.right(), y)
            line.setPen(pen)
            line.setZValue(11)
            self._scene.addItem(line)
            self._crop_grid_items.append(line)

    def cropRect(self) -> QRectF | None:
        return self._crop_full

    def setCropRect(self, rect: QRectF | None):
        if self._item is None or self._orig is None:
            return
        if rect is None or rect.isEmpty():
            self._crop_full = None
        else:
            self._crop_full = rect.intersected(QRectF(self._orig.rect()))
        self._refresh_pixmap()

    def resetCrop(self):
        self.setCropRect(None)

    def applyCrop(self):
        local = self._crop_local_rect
        self.exitCropMode()
        if local is None or local.width() <= 2 or local.height() <= 2:
            self.cropCancelled.emit()
            return
        origin = self._crop_full.topLeft() if self._crop_full is not None else QPointF(0, 0)
        absolute = QRectF(
            origin.x() + local.x(),
            origin.y() + local.y(),
            local.width(),
            local.height(),
        )
        if self._orig is not None:
            absolute = absolute.intersected(QRectF(self._orig.rect()))
            if absolute.width() <= 2 or absolute.height() <= 2:
                return
        self._crop_full = absolute
        self._refresh_pixmap()
        self.cropApplied.emit(QRectF(absolute))

    def cancelCrop(self):
        self.exitCropMode()
        self.cropCancelled.emit()

    def _refresh_pixmap(self):
        if self._item is None or self._orig is None:
            return
        if self._crop_full is None:
            pm = self._orig
        else:
            pm = self._orig.copy(self._crop_full.toAlignedRect())
        self._pixmap = pm
        self._item.setPixmap(pm)
        self._item.setTransformOriginPoint(self._item.boundingRect().center())
        self._after_transform()

    def mousePressEvent(self, event):
        if self._crop_mode and event.button() == Qt.MouseButton.LeftButton:
            if self._item is None or self._crop_locked:
                return
            pos = self.mapToScene(event.position().toPoint())
            local = self._item.mapFromScene(pos)
            if not self._item.boundingRect().contains(local):
                return
            if self._crop_local_rect is not None and self._crop_local_rect.contains(local):
                # Клик внутри уже выделенной области — двигаем её целиком.
                self._press_pos = event.position()
                self._press_had_selection = True
                self._crop_move_start = local
                self._crop_move_rect = QRectF(self._crop_local_rect)
                return
            self._press_pos = event.position()
            self._press_had_selection = self._crop_local_rect is not None
            self._crop_start_local = local
            self._crop_local_rect = None
            if self._crop_rect_item is not None:
                self._scene.removeItem(self._crop_rect_item)
            pen = QPen(CROP_GUIDE_COLOR, self._crop_border_width, Qt.PenStyle.SolidLine)
            pen.setCosmetic(True)
            self._crop_rect_item = QGraphicsRectItem()
            self._crop_rect_item.setPen(pen)
            self._crop_rect_item.setZValue(10)
            self._scene.addItem(self._crop_rect_item)
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._crop_mode and self._crop_move_start is not None:
            pos = self.mapToScene(event.position().toPoint())
            self._move_crop_to(self._item.mapFromScene(pos))
            return
        if (
            self._crop_mode
            and self._crop_start_local is not None
            and self._crop_rect_item is not None
            and self._item is not None
        ):
            pos = self.mapToScene(event.position().toPoint())
            local = self._item.mapFromScene(pos)
            rect = QRectF(self._crop_start_local, local).normalized()
            rect = rect.intersected(self._item.boundingRect())
            self._crop_local_rect = rect
            self._crop_rect_item.setRect(
                self._item.mapToScene(rect).boundingRect()
            )
            self._update_crop_grid()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._crop_mode and event.button() == Qt.MouseButton.LeftButton:
            press_pos = self._press_pos
            had_selection = self._press_had_selection
            self._press_pos = None
            self._press_had_selection = False
            self._crop_start_local = None
            self._crop_move_start = None
            self._crop_move_rect = None
            # a repeated click on the photo (no drag) cancels the selection
            if (
                had_selection
                and press_pos is not None
                and abs(event.position().x() - press_pos.x()) < CROP_CLICK_THRESHOLD
                and abs(event.position().y() - press_pos.y()) < CROP_CLICK_THRESHOLD
            ):
                self.cancelCrop()
                return
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if not self._crop_mode:
            self.toggleFit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._fit_mode and self._item is not None:
            self.fitInView(self._item, Qt.AspectRatioMode.KeepAspectRatio)

    def _after_transform(self):
        if self._item is None:
            return
        self._scene.setSceneRect(self._item.sceneBoundingRect())
        if self._fit_mode:
            self.fitInView(self._item, Qt.AspectRatioMode.KeepAspectRatio)

    def zoomFactor(self) -> float:
        return self.transform().m11()

    def toggleFit(self):
        if self._item is None:
            return
        self._fit_mode = not self._fit_mode
        if self._fit_mode:
            self.fitInView(self._item, Qt.AspectRatioMode.KeepAspectRatio)
        else:
            self.resetTransform()
            self.centerOn(self._item)
        self.zoomChanged.emit(self.transform().m11())

    def wheelEvent(self, event):
        if self._item is None:
            return
        factor = 1.25 if event.angleDelta().y() > 0 else 0.8
        scale = self.transform().m11() * factor
        if scale > 20 or scale < 0.02:
            return
        self._fit_mode = False
        self.scale(factor, factor)
        self.zoomChanged.emit(self.transform().m11())
