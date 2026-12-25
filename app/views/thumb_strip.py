"""Горизонтальная лента миниатюр фото."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QWidget,
)

STRIP_ICON = QSize(80, 60)
STRIP_BTN = QSize(92, 72)


class ThumbStrip(QWidget):
    photoChosen = Signal(int)
    stepRequested = Signal(int)  # +1 — следующее фото, -1 — предыдущее

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("thumbStrip")
        self.setFixedHeight(88)
        self._buttons: list[QPushButton] = []
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        self._row = QWidget()
        self._row_l = QHBoxLayout(self._row)
        self._row_l.setContentsMargins(0, 0, 0, 0)
        self._row_l.setSpacing(4)

        self._scroll = QScrollArea()
        self._scroll.setWidget(self._row)
        self._scroll.setWidgetResizable(False)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._scroll.viewport().installEventFilter(self)
        self._row.installEventFilter(self)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._scroll)

    def eventFilter(self, obj, event):
        if event.type() == event.Type.Resize and obj is self._scroll.viewport():
            self._update_row_width()
        elif event.type() == event.Type.Wheel:
            if self._handle_wheel(event):
                return True
        return super().eventFilter(obj, event)

    def _handle_wheel(self, event) -> bool:
        delta = event.angleDelta()
        if delta.isNull():
            return False
        if abs(delta.y()) >= abs(delta.x()):
            # колесо вниз — следующее фото, вверх — предыдущее
            step = -1 if delta.y() > 0 else 1
        else:
            step = 1 if delta.x() > 0 else -1
        self.stepRequested.emit(step)
        event.accept()
        return True

    def wheelEvent(self, event):  # noqa: N802
        if self._handle_wheel(event):
            return
        super().wheelEvent(event)

    def _update_row_width(self):
        # Ряд ровно по содержимому: тогда QHBoxLayout не разбрасывает пустое
        # место между кнопками. Пока карточки не заполняют вьюпорт, центрируем сам
        # ряд через QScrollArea; при переполнении — обычная прокрутка слева.
        content = sum(b.width() for b in self._buttons)
        content += self._row_l.spacing() * max(0, len(self._buttons) - 1)
        viewport = self._scroll.viewport().width()
        self._row.setFixedSize(content, STRIP_BTN.height())
        self._row_l.activate()
        centered = content < viewport
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter if centered else Qt.AlignmentFlag.AlignLeft)
        sb = self._scroll.horizontalScrollBar()
        sb.setRange(0, 0 if centered else max(0, content - viewport))

    def setCurrentRow(self, row: int):
        if 0 <= row < len(self._buttons):
            btn = self._buttons[row]
            if not btn.isChecked():
                btn.setChecked(True)
            vp = self._scroll.viewport().width()
            target = btn.x() - max(0, (vp - btn.width()) // 2)
            self._scroll.horizontalScrollBar().setValue(
                max(0, min(target, self._scroll.horizontalScrollBar().maximum()))
            )

    def count(self) -> int:
        return len(self._buttons)

    def clear(self):
        for btn in self._buttons:
            self._group.removeButton(btn)
            self._row_l.removeWidget(btn)
            btn.setParent(None)
            btn.deleteLater()
        self._buttons.clear()
        self._update_row_width()

    def addPhoto(self, icon: QIcon | None, tooltip: str = ""):
        btn = QPushButton()
        btn.setObjectName("thumbBtn")
        btn.setCheckable(True)
        btn.setFixedSize(STRIP_BTN)
        btn.setToolTip(tooltip)
        if icon is not None and not icon.isNull():
            btn.setIcon(icon)
            btn.setIconSize(STRIP_ICON)
        row = len(self._buttons)
        btn.clicked.connect(lambda _=False, i=row: self.photoChosen.emit(i))
        btn.installEventFilter(self)
        self._group.addButton(btn)
        self._buttons.append(btn)
        self._row_l.addWidget(btn)
        self._update_row_width()

    def setIcon(self, row: int, icon: QIcon):
        if 0 <= row < len(self._buttons):
            self._buttons[row].setIcon(icon)
            self._buttons[row].setIconSize(STRIP_ICON)
