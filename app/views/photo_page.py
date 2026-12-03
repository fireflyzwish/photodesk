import hashlib
import logging
import os
import tempfile

from PySide6.QtCore import (
    QObject,
    QPointF,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QSplitterHandle,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import CaptionLabel, PushButton

from app import theme
from app.commands import CropCommand, FlipCommand, RotateCommand, UndoStack
from app.i18n import t
from app.imaging import format_exif_dt, human_size, mtime_str
from app.models import PhotoListModel
from app.qt_limits import clamp_int32
from app.views.photo_view import PhotoGraphicsView
from app.views.tags import TagsDialog
from app.views.video_player import VideoPlayer

logger = logging.getLogger(__name__)


def _themed_arrow_icon(left: bool, size: int = 24, muted: bool = False) -> QIcon:
    """Стрелка в цвете текста текущей темы.

    ``style().standardIcon(SP_ArrowLeft/Right)`` в Fluent-стиле возвращает
    чёрную стрелку: на тёмной панели она не видна, и кнопка навигации
    выглядела пустым серым прямоугольником.
    """
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(
        theme.color("muted" if muted else "text"),
        max(2, size // 10),
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    cx, cy = size / 2.0, size / 2.0
    arm = size * 0.22
    tip_x = cx - arm * 0.45 if left else cx + arm * 0.45
    tail_x = cx + arm * 0.55 if left else cx - arm * 0.55
    painter.drawLine(QPointF(tip_x, cy), QPointF(tail_x, cy - arm))
    painter.drawLine(QPointF(tip_x, cy), QPointF(tail_x, cy + arm))
    painter.end()
    return QIcon(pm)


class _ProxySignals(QObject):
    ready = Signal(str, str, float, int)  # path, proxy_path, scale, generation


class _ProxyTask(QRunnable):
    """Фоновая генерация уменьшенной копии большого фото."""

    def __init__(self, signals: _ProxySignals, path: str, proxy_path: str,
                 width: int, height: int, generation: int):
        super().__init__()
        self._signals = signals
        self._path = path
        self._proxy_path = proxy_path
        self._width = width
        self._height = height
        self._generation = generation

    def run(self):
        try:
            from PIL import Image

            tmp = f"{self._proxy_path}.{os.getpid()}.part"
            with Image.open(self._path) as im:
                im.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
                im.convert("RGB").save(tmp, "JPEG", quality=85)
            os.replace(tmp, self._proxy_path)
            scale = max(self._width, self._height) / 2048.0
            self._signals.ready.emit(self._path, self._proxy_path, scale, self._generation)
        except Exception:
            logger.debug("proxy generation failed for %s", self._path, exc_info=True)


def _nav_button_style() -> str:
    """Контрастный hover/pressed/disabled для кнопок прокрутки карусели."""
    pal = theme.current()
    return f"""
        QPushButton#navBtn {{
            background: {pal['btn_bg']};
            border: 1px solid {pal['btn_border']};
            border-radius: 6px;
        }}
        QPushButton#navBtn:hover:enabled {{
            background: #333842;
            border-color: {pal['accent']};
        }}
        QPushButton#navBtn:pressed:enabled {{ background: #2a2f38; }}
        QPushButton#navBtn:disabled {{ border-color: {pal['border']}; }}
    """


STRIP_ICON = QSize(80, 60)
STRIP_BTN = QSize(92, 72)


class ThumbStrip(QWidget):
    photoChosen = Signal(int)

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
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
        )
        self._scroll.viewport().installEventFilter(self)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._scroll)

    def eventFilter(self, obj, event):
        if obj is self._scroll.viewport() and event.type() == event.Type.Resize:
            self._update_row_width()
        return super().eventFilter(obj, event)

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
        self._scroll.setAlignment(
            Qt.AlignmentFlag.AlignHCenter if centered else Qt.AlignmentFlag.AlignLeft
        )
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
        self._group.addButton(btn)
        self._buttons.append(btn)
        self._row_l.addWidget(btn)
        self._update_row_width()

    def setIcon(self, row: int, icon: QIcon):
        if 0 <= row < len(self._buttons):
            self._buttons[row].setIcon(icon)
            self._buttons[row].setIconSize(STRIP_ICON)


class CollapsibleSplitterHandle(QSplitterHandle):
    """Ручка сплиттера с кнопкой сворачивания боковых панелей."""

    def __init__(self, orientation, parent, collapse_callback):
        super().__init__(orientation, parent)
        self._collapse_callback = collapse_callback
        self._collapsed = False
        self.setObjectName("collapsibleHandle")
        self.setFixedWidth(16)
        self._btn = QPushButton(self)
        self._btn.setObjectName("collapseBtn")
        self._btn.setFixedSize(16, 40)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setToolTip(t('ui_7b52c44ae608', "Свернуть/развернуть боковые панели"))
        self._btn.clicked.connect(self._collapse_callback)
        self._update_icon(False)

    def _update_icon(self, collapsed: bool):
        self._collapsed = collapsed
        self._btn.setIcon(_themed_arrow_icon(collapsed))

    def set_collapsed(self, collapsed: bool):
        self._update_icon(collapsed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._btn.move(0, (self.height() - self._btn.height()) // 2)


class CollapsibleSplitter(QSplitter):
    """Сплиттер с кнопкой, сворачивающей обе боковые панели."""

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self._left_collapsed = False
        self._left_widget = None
        self._left_size = 320
        self._left_min = 0
        # индекс → минимальная ширина боковых панелей (центр не трогаем)
        self._side_mins: dict[int, int] = {}
        self._saved_sizes: list[int] = []

    def addWidget(self, widget):
        idx = self.count()
        if idx == 0:
            self._left_widget = widget
            self._left_min = widget.minimumWidth()
            self._left_size = self._left_min or 320
        if idx != 1:
            self._side_mins[idx] = widget.minimumWidth()
        super().addWidget(widget)

    def createHandle(self):
        if self.count() == 1:
            return CollapsibleSplitterHandle(self.orientation(), self, self._toggle_left)
        return super().createHandle()

    def _toggle_left(self):
        if self._left_widget is None:
            return
        sizes = list(self.sizes())
        if self._left_collapsed:
            # вернуть минимальную ширину ДО setSizes, иначе размер
            # останется нулевым и панели не откроются обратно
            for idx, minimum in self._side_mins.items():
                w = self.widget(idx)
                if w is not None:
                    w.setMinimumWidth(minimum)
            if len(self._saved_sizes) == len(sizes) and sum(self._saved_sizes) > 0:
                self.setSizes(self._saved_sizes)
            elif len(sizes) > 1:
                # запасной вариант: поровну остальным панелям
                rest = max(1, (self.width() - self._left_size) // (len(sizes) - 1))
                self.setSizes([self._left_size] + [rest] * (len(sizes) - 1))
        else:
            if sizes and sizes[0] > 0:
                self._left_size = sizes[0]
            self._saved_sizes = sizes
            # сворачиваем обе боковые панели, оставляя только фото
            for idx in self._side_mins:
                w = self.widget(idx)
                if w is not None:
                    w.setMinimumWidth(0)
            self.setSizes([0 if idx in self._side_mins else size
                           for idx, size in enumerate(sizes)])
        self._left_collapsed = not self._left_collapsed
        # Update handle icon
        handle = self.handle(1)
        if isinstance(handle, CollapsibleSplitterHandle):
            handle.set_collapsed(self._left_collapsed)

    def set_left_collapsed(self, collapsed: bool):
        if self._left_collapsed != collapsed:
            self._toggle_left()


class _ExportThread(QThread):
    progress = Signal(int)
    done = Signal(str, str, int, int)  # source path, new path, w, h
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, path, rotation, flip_h, flip_v, crop_tuple):
        super().__init__()
        self.path = path
        self.rotation = rotation
        self.flip_h = flip_h
        self.flip_v = flip_v
        self.crop_tuple = crop_tuple
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            from app.imaging import export_edits
            w, h, out = export_edits(
                self.path, self.rotation, self.flip_h, self.flip_v, self.crop_tuple,
                progress_callback=lambda p: self.progress.emit(p),
                cancel_check=lambda: self._cancel,
            )
            if self._cancel:
                self.cancelled.emit()
                return
            self.done.emit(self.path, out, w, h)
        except RuntimeError as e:
            if "cancelled" in str(e):
                self.cancelled.emit()
            else:
                self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(str(e))


class PhotoPage(QWidget):
    backRequested = Signal()
    currentIndexChanged = Signal(int)
    photoEdited = Signal(str)
    ratingChanged = Signal()

    def __init__(self, model: PhotoListModel, parent=None):
        super().__init__(parent)
        self.model = model
        self._pos = -1
        self._current_path: str | None = None
        self._rotations: dict[str, float] = {}
        self._rot_bases: dict[str, float] = {}
        self._rot_fines: dict[str, float] = {}
        self._flips: dict[str, tuple[bool, bool]] = {}
        self._crops: dict[str, QRectF] = {}
        self._undo_stacks: dict[str, UndoStack] = {}
        self._proxy_path: str | None = None
        self._proxy_scale: float = 1.0
        self._proxy_generation = 0
        self._proxy_signals = _ProxySignals(self)
        self._proxy_signals.ready.connect(self._on_proxy_ready)
        self._undo_stack: UndoStack | None = None
        self._suppress_angle = False
        self._strip_positions: list[int] = []

        # --- TOP BAR ---
        top = QWidget()
        # ссылка нужна _toggle_fullscreen (F11): раньше top был локальной
        # переменной и полноэкранный режим падал с AttributeError
        self.top = top
        top.setObjectName("editTop")
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(12, 8, 12, 8)
        top_l.setSpacing(8)

        self.back_btn = PushButton("← К библиотеке")
        self.back_btn.clicked.connect(self.backRequested)
        top_l.addWidget(self.back_btn)

        # Navigation buttons will be placed next to the thumb strip
        self.strip = ThumbStrip()
        self.strip.photoChosen.connect(self._on_strip_chosen)

        # Create a container for strip + nav buttons
        strip_container = QWidget()
        strip_l = QHBoxLayout(strip_container)
        strip_l.setContentsMargins(0, 0, 0, 0)
        strip_l.setSpacing(8)  # компактный, но видимый зазор до карусели

        # Обычный QPushButton вместо qfluentwidgets: он honors QSS, поэтому
        # hover/pressed/disabled состояния работают предсказуемо.
        self.prev_btn = QPushButton()
        self.prev_btn.setObjectName("navBtn")
        self.prev_btn.setFixedSize(36, 72)
        self.prev_btn.setIconSize(QSize(18, 18))
        self.prev_btn.setToolTip(t('ui_9fb66cdb959d', "Предыдущее фото"))
        self.prev_btn.clicked.connect(lambda: self.navigate(-1))
        strip_l.addWidget(self.prev_btn)

        strip_l.addWidget(self.strip, 1)

        self.next_btn = QPushButton()
        self.next_btn.setObjectName("navBtn")
        self.next_btn.setFixedSize(36, 72)
        self.next_btn.setIconSize(QSize(18, 18))
        self.next_btn.setToolTip(t('ui_4c469deb895a', "Следующее фото"))
        self.next_btn.clicked.connect(lambda: self.navigate(1))
        strip_l.addWidget(self.next_btn)
        self._apply_nav_style()

        top_l.addWidget(strip_container, 1)

        # NO fullscreen button (removed per requirements)

        # --- VIEW STACK (Photo / Video) ---
        self.view = PhotoGraphicsView()

        self.video_player = VideoPlayer(self)
        self.video_widget = self.video_player.video_widget
        self.player = self.video_player.player
        self._audio_output = self.video_player.audio_output
        self._view_stack = QStackedWidget()
        self._view_stack.addWidget(self.view)
        self._view_stack.addWidget(self.video_widget)
        self._seeking = False
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)

        # --- LEFT PANEL (EDITING) ---
        panel = QWidget()
        panel.setObjectName("editPanel")
        panel_l = QVBoxLayout(panel)
        panel_l.setContentsMargins(12, 12, 12, 12)
        panel_l.setSpacing(8)

        tools_title = QLabel(t('ui_29f74d4302a6', "Редактирование"))
        tools_title.setObjectName("panelTitle")
        panel_l.addWidget(tools_title)

        # --- Rotate 90 ---
        rot_title = CaptionLabel("Поворот")
        panel_l.addWidget(rot_title)
        rotate_row = QHBoxLayout()
        rotate_row.setSpacing(6)
        self.rot_l_btn = PushButton("⟲ 90°")
        self.rot_l_btn.clicked.connect(lambda: self._rotate(-1))
        self.rot_r_btn = PushButton("⟳ 90°")
        self.rot_r_btn.clicked.connect(lambda: self._rotate(1))
        self.rot_180_btn = PushButton("180°")
        self.rot_180_btn.clicked.connect(lambda: self._rotate(2))
        for b in (self.rot_l_btn, self.rot_r_btn, self.rot_180_btn):
            b.setMinimumHeight(34)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        rotate_row.addWidget(self.rot_l_btn)
        rotate_row.addWidget(self.rot_r_btn)
        rotate_row.addWidget(self.rot_180_btn)
        panel_l.addLayout(rotate_row)

        # --- Arbitrary rotation (real-time) ---
        angle_row = QHBoxLayout()
        angle_row.setSpacing(8)
        self.angle_spin = QDoubleSpinBox()
        self.angle_spin.setRange(-360.0, 360.0)
        self.angle_spin.setSingleStep(1.0)
        self.angle_spin.setDecimals(1)
        self.angle_spin.setSuffix("°")
        self.angle_spin.setValue(0.0)
        self.angle_spin.valueChanged.connect(self._on_angle_changed)
        angle_row.addWidget(self.angle_spin, 1)
        panel_l.addLayout(angle_row)

        # --- Flip ---
        flip_title = CaptionLabel("Отражение")
        panel_l.addWidget(flip_title)
        flip_row = QHBoxLayout()
        flip_row.setSpacing(6)
        self.flip_h_btn = PushButton("↔ По гориз.")
        self.flip_h_btn.clicked.connect(self._flip_h)
        self.flip_v_btn = PushButton("↕ По верт.")
        self.flip_v_btn.clicked.connect(self._flip_v)
        for b in (self.flip_h_btn, self.flip_v_btn):
            b.setMinimumHeight(34)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        flip_row.addWidget(self.flip_h_btn)
        flip_row.addWidget(self.flip_v_btn)
        panel_l.addLayout(flip_row)

        # --- Crop ---
        crop_title = CaptionLabel("Обрезка")
        panel_l.addWidget(crop_title)
        self.crop_btn = PushButton("Выделить область")
        self.crop_btn.clicked.connect(self._toggle_crop)
        panel_l.addWidget(self.crop_btn)

        crop_opts = QHBoxLayout()
        crop_opts.setSpacing(8)
        self.crop_border_spin = QDoubleSpinBox()
        self.crop_border_spin.setRange(0.5, 10.0)
        self.crop_border_spin.setSingleStep(0.5)
        self.crop_border_spin.setDecimals(1)
        self.crop_border_spin.setValue(2.5)
        self.crop_sections_spin = QSpinBox()
        self.crop_sections_spin.setRange(1, 16)
        self.crop_sections_spin.setValue(9)
        for hint, spin in (
            ("Граница", self.crop_border_spin),
            ("Секции", self.crop_sections_spin),
        ):
            col = QVBoxLayout()
            col.setSpacing(2)
            lbl = QLabel(hint)
            lbl.setObjectName("cropHint")
            col.addWidget(lbl)
            spin.setMinimumHeight(28)
            col.addWidget(spin)
            crop_opts.addLayout(col, 1)
        self.crop_border_spin.valueChanged.connect(self._on_crop_guides_changed)
        self.crop_sections_spin.valueChanged.connect(self._on_crop_guides_changed)
        panel_l.addLayout(crop_opts)

        self.crop_lock_btn = QPushButton(t('ui_a7f2669283b9', "🔓 Свободно"))
        self.crop_lock_btn.setObjectName("cropLockBtn")
        self.crop_lock_btn.setCheckable(True)
        self.crop_lock_btn.setToolTip(t('ui_a6fe476ec340', "Зафиксировать область — клик внутри двигает её"))
        self.crop_lock_btn.toggled.connect(self._on_crop_lock_toggled)
        panel_l.addWidget(self.crop_lock_btn)

        self.crop_apply_btn = PushButton("Применить")
        self.crop_apply_btn.setEnabled(False)
        self.crop_apply_btn.clicked.connect(self.view.applyCrop)
        panel_l.addWidget(self.crop_apply_btn)

        self.crop_cancel_btn = PushButton("Отмена")
        self.crop_cancel_btn.setEnabled(False)
        self.crop_cancel_btn.clicked.connect(self.view.cancelCrop)
        panel_l.addWidget(self.crop_cancel_btn)

        # --- RIGHT PANEL (INFORMATION) ---
        info_panel = QWidget()
        info_panel.setObjectName("infoPanel")
        info_l = QVBoxLayout(info_panel)
        info_l.setContentsMargins(12, 12, 12, 12)
        info_l.setSpacing(8)

        info_title = QLabel(t('ui_e2a01094ae60', "Информация"))
        info_title.setObjectName("panelTitle")
        info_l.addWidget(info_title)

        self.name_label = QLabel("—")
        self.name_label.setObjectName("photoName")
        self.name_label.setWordWrap(True)
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info_l.addWidget(self.name_label)

        self.meta_label = CaptionLabel("")
        self.meta_label.setWordWrap(True)
        self.meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info_l.addWidget(self.meta_label)

        # --- Теги ---
        info_l.addWidget(CaptionLabel("Теги"))
        self.tags_label = CaptionLabel("—")
        self.tags_label.setWordWrap(True)
        info_l.addWidget(self.tags_label)
        self.tags_btn = PushButton("Теги…")
        self.tags_btn.clicked.connect(self._open_tags_dialog_current)
        info_l.addWidget(self.tags_btn)

        # --- Оценка 1..10 ---
        rating_head = QHBoxLayout()
        rating_head.setContentsMargins(0, 0, 0, 0)
        rating_head.addWidget(CaptionLabel("Оценка"))
        self.rating_label = CaptionLabel("без оценки")
        rating_head.addWidget(self.rating_label, 0, Qt.AlignmentFlag.AlignRight)
        info_l.addLayout(rating_head)

        rating_row = QHBoxLayout()
        rating_row.setContentsMargins(0, 0, 0, 0)
        rating_row.setSpacing(1)
        self._star_buttons: list[QPushButton] = []
        for n in range(1, 11):
            star = QPushButton("★")
            star.setObjectName("starBtn")
            star.setCheckable(True)
            star.setFixedSize(27, 30)
            star.setToolTip(f"{n} из 10 (повторный клик снимает оценку)")
            star.clicked.connect(lambda _=False, k=n: self._on_star_clicked(k))
            self._star_buttons.append(star)
            rating_row.addWidget(star)
        rating_row.addStretch(1)
        info_l.addLayout(rating_row)

        # --- EXIF / locals ---
        info_l.addWidget(CaptionLabel("EXIF"))
        self.exif_hint = QLabel(t('ui_f33626570359', "EXIF-данные недоступны"))
        self.exif_hint.setObjectName("exifHint")
        self.exif_hint.setWordWrap(True)
        self.exif_hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info_l.addWidget(self.exif_hint)

        info_l.addWidget(CaptionLabel("Расположение"))
        self.location_label = CaptionLabel("—")
        self.location_label.setWordWrap(True)
        info_l.addWidget(self.location_label)

        info_l.addWidget(CaptionLabel("Метаданные"))
        self.path_label = CaptionLabel("")
        self.path_label.setWordWrap(True)
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info_l.addWidget(self.path_label)

        info_l.addStretch(1)

        panel_l.addStretch(1)

        self.reveal_btn = PushButton("В проводнике")
        self.reveal_btn.clicked.connect(self._reveal_in_explorer)
        panel_l.addWidget(self.reveal_btn)

        self.undo_btn = PushButton("Отменить")
        self.undo_btn.clicked.connect(self._undo)
        panel_l.addWidget(self.undo_btn)

        self.apply_btn = PushButton("Применить изменения")
        self.apply_btn.setObjectName("applyBtn")
        self.apply_btn.clicked.connect(self._apply_changes)
        panel_l.addWidget(self.apply_btn)

        self.discard_btn = PushButton("Сбросить")
        self.discard_btn.clicked.connect(self._discard_changes)
        panel_l.addWidget(self.discard_btn)

        # кнопки панели редактирования: по ширине панели, не выходят за пределы
        for b in (
            self.crop_btn, self.crop_apply_btn, self.crop_cancel_btn,
            self.reveal_btn, self.apply_btn, self.discard_btn,
            self.undo_btn,
            self.rot_l_btn, self.rot_r_btn, self.rot_180_btn,
            self.flip_h_btn, self.flip_v_btn,
        ):
            b.setMinimumHeight(34)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.crop_btn.setMinimumHeight(34)

        self.view.cropApplied.connect(self._on_crop_applied)
        self.view.cropCancelled.connect(self._on_crop_cancelled)

        # --- BODY: Collapsible splitter ---
        panel_scroll = QScrollArea()
        self.panel_scroll = panel_scroll  # используется _toggle_fullscreen
        panel_scroll.setWidgetResizable(True)
        panel_scroll.setFrameShape(QFrame.Shape.NoFrame)
        panel_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        panel.setMinimumWidth(300)
        panel_scroll.setWidget(panel)
        panel_scroll.setMinimumWidth(300)

        info_scroll = QScrollArea()
        self.info_scroll = info_scroll
        info_scroll.setWidgetResizable(True)
        info_scroll.setFrameShape(QFrame.Shape.NoFrame)
        info_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        info_panel.setMinimumWidth(300)
        info_scroll.setWidget(info_panel)
        info_scroll.setMinimumWidth(300)

        body = CollapsibleSplitter(Qt.Orientation.Horizontal)
        self._body = body
        body.addWidget(panel_scroll)
        body.addWidget(self._view_stack)
        body.addWidget(info_scroll)
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setStretchFactor(2, 0)
        # обе боковые панели можно схлопнуть; центральное фото — нет
        body.setCollapsible(0, True)
        body.setCollapsible(1, False)
        body.setCollapsible(2, True)
        body.setSizes([300, 700, 300])

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(top)
        layout.addWidget(body, 1)

        # --- VIDEO CONTROLS ---
        self.video_controls = QWidget()
        vc_root = QVBoxLayout(self.video_controls)
        vc_root.setContentsMargins(12, 6, 12, 6)
        vc_root.setSpacing(4)

        # Seek row with interactive slider
        seek_row = QHBoxLayout()
        seek_row.setSpacing(8)
        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setMinimumWidth(90)
        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setRange(0, 1000)
        self.seek_slider.setMouseTracking(True)
        self.seek_slider.sliderPressed.connect(self._on_seek_pressed)
        self.seek_slider.sliderReleased.connect(self._on_seek_released)
        self.seek_slider.sliderMoved.connect(self._on_seek_moved)
        # Click anywhere on slider to seek
        self.seek_slider.mousePressEvent = self._seek_mouse_press
        self.seek_slider.mouseMoveEvent = self._seek_mouse_move
        self.seek_slider.mouseReleaseEvent = self._seek_mouse_release
        seek_row.addWidget(self.time_label)
        seek_row.addWidget(self.seek_slider, 1)
        vc_root.addLayout(seek_row)

        # Control row
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        ctrl_row.addStretch(1)
        self.play_btn = PushButton("Старт")
        self.play_btn.clicked.connect(self.player.play)
        self.pause_btn = PushButton("Пауза")
        self.pause_btn.clicked.connect(self.player.pause)
        self.stop_btn = PushButton("Стоп")
        self.stop_btn.clicked.connect(self.player.stop)
        self.loop_cb = QCheckBox(t('ui_7068035f5f9d', "Автоповтор"))
        self.loop_cb.setChecked(True)
        self.loop_cb.toggled.connect(self._on_loop_toggled)
        self.mute_btn = PushButton("Без звука")
        self.mute_btn.setCheckable(True)
        self.mute_btn.toggled.connect(self._on_mute_toggled)
        ctrl_row.addWidget(self.play_btn)
        ctrl_row.addWidget(self.pause_btn)
        ctrl_row.addWidget(self.stop_btn)
        ctrl_row.addWidget(self.loop_cb)
        ctrl_row.addWidget(self.mute_btn)

        vol_label = QLabel(t('ui_621777004a1a', "Громкость"))
        ctrl_row.addWidget(vol_label)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.setFixedWidth(120)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        ctrl_row.addWidget(self.volume_slider)
        ctrl_row.addStretch(1)
        vc_root.addLayout(ctrl_row)
        layout.addWidget(self.video_controls)
        self.video_controls.hide()

        self.model.modelReset.connect(self._on_model_reset)
        self.model.dataChanged.connect(self._on_model_data_changed)

    def _undo(self):
        if self._undo_stack is not None and self._undo_stack.undo():
            self._sync_from_undo_stack()

    def _sync_from_undo_stack(self):
        if self._undo_stack is None:
            return
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        st = self._undo_stack.state
        self._rotations[path] = st["rotation"]
        self._rot_bases[path] = st["rotation"]
        self._rot_fines[path] = 0.0
        self._flips[path] = (st["flip_h"], st["flip_v"])
        self._crops[path] = st["crop"]
        self.view.setRotation(st["rotation"])
        self.view.setFlip(st["flip_h"], st["flip_v"])
        self.view.setCropRect(st["crop"])
        self._suppress_angle = True
        self.angle_spin.setValue(0.0)
        self._suppress_angle = False

    def _seek_mouse_press(self, event):
        """Handle mouse press on seek slider - click to seek."""
        if event.button() == Qt.MouseButton.LeftButton:
            self._seeking = True
            self._seek_to_position(event.position().x())
            event.accept()
        else:
            QSlider.mousePressEvent(self.seek_slider, event)

    def _seek_mouse_move(self, event):
        """Handle mouse move on seek slider - drag to seek with live preview."""
        if event.buttons() & Qt.MouseButton.LeftButton and self._seeking:
            self._seek_to_position(event.position().x(), update_preview=True)
            event.accept()
        else:
            QSlider.mouseMoveEvent(self.seek_slider, event)

    def _seek_mouse_release(self, event):
        """Handle mouse release on seek slider."""
        if event.button() == Qt.MouseButton.LeftButton and self._seeking:
            self._seeking = False
            self.player.setPosition(clamp_int32(self.seek_slider.value()))
            event.accept()
        else:
            QSlider.mouseReleaseEvent(self.seek_slider, event)

    def _seek_to_position(self, x: float, update_preview: bool = False):
        """Convert x coordinate to position and seek."""
        slider = self.seek_slider
        if slider.width() <= 0:
            return
        # В PySide6 нет QStyle::styleOptionForControl (метод C++ не выставлен
        # в Python), поэтому опцию слайдера собираем сами — иначе любой
        # клик по таймлайну падал с AttributeError.
        opt = QStyleOptionSlider()
        slider.initStyleOption(opt)
        style = slider.style()
        groove_rect = style.subControlRect(
            QStyle.ComplexControl.CC_Slider,
            opt,
            QStyle.SubControl.SC_SliderGroove,
            slider,
        )
        handle_rect = style.subControlRect(
            QStyle.ComplexControl.CC_Slider,
            opt,
            QStyle.SubControl.SC_SliderHandle,
            slider,
        )
        if groove_rect.width() <= 0:
            return
        # Рабочий ход — желоб без половин ручки: так клик по её центру даёт
        # ровно текущее значение, как в штатном QSlider.
        span = groove_rect.width() - handle_rect.width()
        if span <= 0:
            return
        pos = int(x - groove_rect.left() - handle_rect.width() / 2)
        pos = max(0, min(pos, span))
        position = clamp_int32(
            style.sliderValueFromPosition(
                slider.minimum(),
                slider.maximum(),
                pos,
                span,
                opt.upsideDown,
            )
        )
        slider.setValue(position)
        self._update_time_label(position, self.player.duration())
        if update_preview:
            # For live preview during drag, we can update the position without
            # actually seeking the player (to avoid stutter). The actual seek
            # happens on release.
            pass

    def _apply_nav_style(self):
        """Перерисовать стрелки и состояние кнопок под текущую тему/позицию."""
        self.prev_btn.setStyleSheet(_nav_button_style())
        self.next_btn.setStyleSheet(_nav_button_style())
        self.prev_btn.setIcon(
            _themed_arrow_icon(left=True, muted=not self.prev_btn.isEnabled())
        )
        self.next_btn.setIcon(
            _themed_arrow_icon(left=False, muted=not self.next_btn.isEnabled())
        )

    def _update_nav_buttons(self):
        """Упёрлись в начало/конец ленты — приглушаем соответствующую стрелку."""
        count = self.model.photoCount() if self.model is not None else 0
        prev_enabled = self._pos > 0
        next_enabled = 0 <= self._pos < count - 1
        if (self.prev_btn.isEnabled() == prev_enabled
                and self.next_btn.isEnabled() == next_enabled):
            return
        self.prev_btn.setEnabled(prev_enabled)
        self.next_btn.setEnabled(next_enabled)
        self._apply_nav_style()

    def applyTheme(self):
        """Перечитать палитру темы (фон просмотрщика и иконки стрелок)."""
        self.view.setBackgroundBrush(theme.color("viewer_bg"))
        self._apply_nav_style()
        # Иконки рисуются цветом текста текущей темы — при переключении
        # светлая/тёмная их нужно пересоздать, иначе они станут невидимыми.
        for i in range(1, self._body.count()):
            handle = self._body.handle(i)
            if isinstance(handle, CollapsibleSplitterHandle):
                handle._update_icon(handle._collapsed)

    def shutdown(self, ms: int = 5000):
        """Отменить и дождаться экспорта (вызывается при выходе из приложения)."""
        thread = getattr(self, "_export_thread", None)
        if thread is not None and thread.isRunning():
            thread.cancel()
            thread.wait(ms)

    def closeEvent(self, event):
        """Освободить ресурсы медиаплеера при закрытии страницы."""
        self._stop_player()
        super().closeEvent(event)

    def hideEvent(self, event):
        """Остановить воспроизведение при уходе со страницы."""
        self._stop_player()
        super().hideEvent(event)

    def _stop_player(self):
        self.video_player.stop()

    def open(self, index: int):
        """Открыть фото по номеру строки модели (переводится в позицию фото)."""
        pos = self._pos_from_row(index)
        if pos < 0:
            return
        self._pos = pos
        self._current_path = self.model.photoList()[pos]["path"]
        self._sync_strip()
        self._load(pos)
        self.view.setFocus(Qt.FocusReason.OtherFocusReason)

    def _photo_rows(self) -> list[int]:
        return self.model.photoRows()

    def _pos_from_row(self, model_row: int) -> int:
        try:
            return self._photo_rows().index(model_row)
        except ValueError:
            return -1

    def _row_from_pos(self, pos: int) -> int:
        rows = self._photo_rows()
        if 0 <= pos < len(rows):
            return rows[pos]
        return -1

    def _ensure_loaded(self, pos: int) -> bool:
        """Догрузить страницы модели, пока нет позиции pos (модель подгружает ленту частями)."""
        while pos >= self.model.photoCount() and self.model.canFetchMore():
            self.model.fetchMore()
        return 0 <= pos < self.model.photoCount()

    def navigate(self, delta: int):
        cur = self._pos
        new_pos = cur + delta
        if delta > 0:
            self._ensure_loaded(new_pos)
        if 0 <= new_pos < self.model.photoCount():
            self._load(new_pos)

    def _toggle_fullscreen(self):
        w = self.window()
        if w.isFullScreen():
            w.showNormal()
            self.top.show()
            self.panel_scroll.show()
            self.info_scroll.show()
            # безусловный show() оставлял полосу видеоуправления поверх фото
            self.video_controls.setVisible(
                getattr(self, "_vc_before_fullscreen", False)
            )
        else:
            self._vc_before_fullscreen = self.video_controls.isVisible()
            w.showFullScreen()
            self.top.hide()
            self.panel_scroll.hide()
            self.info_scroll.hide()
            self.video_controls.hide()

    def _load(self, pos: int):
        self._pos = pos
        self._update_nav_buttons()
        photos = self.model.photoList()
        if not (0 <= pos < len(photos)):
            return
        photo = photos[pos]
        self.currentIndexChanged.emit(self._row_from_pos(pos))
        path = photo["path"]
        self._current_path = path
        self._show_rating(self._current_rating())
        from app.imaging import is_video
        if is_video(path):
            self._view_stack.setCurrentWidget(self.video_widget)
            self.video_player.load(path)
            # по умолчанию без звука
            self.mute_btn.setChecked(True)
            self.video_player.set_muted(True)
            self.mute_btn.setText(t('ui_a07b8e6b73f0', "Включить звук"))
        else:
            self._view_stack.setCurrentWidget(self.view)
            self.video_player.stop()
            # Читаем только заголовок изображения (быстро): LANCZOS-уменьшение
            # для больших фото раньше шло в GUI-потоке и вешало интерфейс.
            view_path = path
            self._proxy_path = None
            self._proxy_scale = 1.0
            self._proxy_generation += 1
            generation = self._proxy_generation
            proxy_path = None
            w0 = h0 = 0
            try:
                from PIL import Image
                with Image.open(path) as im:
                    w0, h0 = im.size
                if max(w0, h0) > 2048:
                    proxy_dir = os.path.join(tempfile.gettempdir(), "photodesk_proxy")
                    os.makedirs(proxy_dir, exist_ok=True)
                    key = hashlib.sha1((path + str(os.path.getmtime(path))).encode()).hexdigest()[:16]
                    proxy_path = os.path.join(proxy_dir, f"{key}.jpg")
                    self._proxy_scale = max(w0, h0) / 2048.0
                    if os.path.exists(proxy_path):
                        self._proxy_path = proxy_path
                        view_path = proxy_path
            except Exception:
                logger.debug("proxy header read failed", exc_info=True)
                self._proxy_scale = 1.0
                proxy_path = None

            if proxy_path and not os.path.exists(proxy_path):
                # Пока фон считает proxy, показываем уменьшенную копию через Qt
                # (setScaledSize — декодирование сразу в нужном размере).
                ok = self.view.load(path, max_side=2048)
                QThreadPool.globalInstance().start(
                    _ProxyTask(self._proxy_signals, path, proxy_path, w0, h0, generation)
                )
            else:
                ok = self.view.load(view_path)
                if not ok and view_path != path:
                    ok = self.view.load(path)
            if ok:
                # crop в координатах оригинала → масштабируем для proxy
                crop = self._crops.get(path)
                if crop is not None and self._proxy_scale != 1.0:
                    s = 1.0 / self._proxy_scale
                    crop = QRectF(crop.x() * s, crop.y() * s, crop.width() * s, crop.height() * s)
                self.view.setCropRect(crop)
                base = self._rot_bases.get(path, 0.0)
                fine = self._rot_fines.get(path, 0.0)
                rot = (base + fine) % 360
                self._rotations[path] = rot
                self.view.setRotation(rot)
                fh, fv = self._flips.get(path, (False, False))
                self.view.setFlip(fh, fv)
                # Undo/Redo стек для этого фото
                stack = self._undo_stacks.setdefault(path, UndoStack())
                self._undo_stack = stack
                stack.state["rotation"] = (base + fine) % 360
                stack.state["flip_h"] = fh
                stack.state["flip_v"] = fv
                stack.state["crop"] = self._crops.get(path)
                self._suppress_angle = True
                self.angle_spin.setValue(fine)
                self._suppress_angle = False
            self.mute_btn.setChecked(False)
            self._audio_output.setMuted(False)
            self.mute_btn.setText(t('ui_812af98b949a', "Без звука"))

        from app.imaging import is_video
        self.video_controls.setVisible(is_video(path))

        self.name_label.setText(photo["name"])
        parts = [human_size(photo["size"])]
        if photo.get("width"):
            parts.append(f"{photo['width']}×{photo['height']}")
        date = format_exif_dt(photo.get("exif_dt")) or mtime_str(photo["mtime"])
        if date:
            parts.append(date)
        self.meta_label.setText("  ".join(parts))
        self.path_label.setText(path)
        self._refresh_tags_current()
        self._load_exif_info(path)

        self.prev_btn.setEnabled(pos > 0)
        self.next_btn.setEnabled(pos < self.model.photoCount() - 1 or self.model.canFetchMore())

        self._sync_strip()
        self._update_crop_buttons(False)

    def _on_proxy_ready(self, path: str, proxy_path: str, scale: float, generation: int):
        """Proxy готов — просто запоминаем его для следующих открытий.

        Картинку НЕ перезагружаем: это сбросило бы поворот/framecrop и дёрнуло
        бы UI. Текущий показ уже использует уменьшенную копию через Qt.
        """
        if generation != self._proxy_generation or path != self._current_path:
            return  # пользователь уже ушёл на другое фото
        self._proxy_path = proxy_path
        self._proxy_scale = scale

    def _on_loop_toggled(self, checked: bool):
        self.video_player.set_loop(checked)

    def _on_volume_changed(self, value: int):
        self.video_player.set_volume(value)

    def _on_mute_toggled(self, checked: bool):
        self.video_player.set_muted(checked)
        self.mute_btn.setText("Включить звук" if checked else "Без звука")

    def _fmt_time(self, ms: int) -> str:
        s = max(0, ms // 1000)
        m, sec = divmod(s, 60)
        h, m = divmod(m, 60)
        if h:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m}:{sec:02d}"

    def _on_duration_changed(self, duration: int):
        # Битые метаданные видео могут дать длительность > int32 (мс) —
        # QSlider.setRange в shiboken падает с OverflowError. Ограничиваем.
        duration = max(0, clamp_int32(duration))
        self.seek_slider.setRange(0, max(1, duration))
        self._update_time_label(self.player.position(), duration)

    def _on_position_changed(self, position: int):
        position = max(0, clamp_int32(position))
        if not self._seeking:
            self.seek_slider.blockSignals(True)
            self.seek_slider.setValue(position)
            self.seek_slider.blockSignals(False)
        self._update_time_label(position, self.player.duration())

    def _update_time_label(self, position: int, duration: int):
        self.time_label.setText(f"{self._fmt_time(position)} / {self._fmt_time(duration)}")

    def _on_seek_pressed(self):
        self._seeking = True

    def _on_seek_moved(self, value: int):
        self._update_time_label(value, self.player.duration())

    def _on_seek_released(self):
        self._seeking = False
        self.player.setPosition(clamp_int32(self.seek_slider.value()))

    def _current_photo(self) -> dict | None:
        photos = self.model.photoList()
        if 0 <= self._pos < len(photos):
            return photos[self._pos]
        return None

    def _on_strip_chosen(self, row: int):
        if 0 <= row < len(self._strip_positions):
            global_pos = self._strip_positions[row]
            if global_pos != self._pos:
                self._load(global_pos)

    def _on_crop_lock_toggled(self, locked: bool):
        self.view.set_crop_locked(locked)
        self.crop_lock_btn.setText("🔒 Зафиксировано" if locked else "🔓 Свободно")

    def _on_crop_guides_changed(self):
        self.view.set_crop_guides(
            self.crop_border_spin.value(), self.crop_sections_spin.value()
        )

    def _refresh_tags_current(self):
        catalog = getattr(self.model, "catalog", None)
        path = self._current_path
        if catalog is None or not path:
            self.tags_label.setText("—")
            return
        try:
            tags = catalog.tags_for_photo(path)
        except Exception:
            logger.debug("tags read failed", exc_info=True)
            self.tags_label.setText("—")
            return
        self.tags_label.setText(", ".join(tags) if tags else "нет тегов")

    def _open_tags_dialog_current(self):
        catalog = getattr(self.model, "catalog", None)
        path = self._current_path
        if catalog is None or not path:
            return
        dlg = TagsDialog(catalog, [path], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._refresh_tags_current()

    def _load_exif_info(self, path: str):
        """Показать EXIF, GPS-координаты и метаданные файла."""
        self.location_label.setText(f"Папка: {os.path.dirname(path)}")
        try:
            from PIL import ExifTags, Image

            with Image.open(path) as im:
                exif = im.getexif()
        except Exception:
            self.exif_hint.setText(t('ui_f33626570359', "EXIF-данные недоступны"))
            return
        if not exif:
            self.exif_hint.setText(t('ui_f33626570359', "EXIF-данные недоступны"))
            return
        labels = {v: k for k, v in ExifTags.TAGS.items()}
        parts = []
        for tag in ("DateTimeOriginal", "Make", "Model", "ExposureTime", "FNumber", "ISOSpeedRatings", "FocalLength"):
            key = labels.get(tag)
            val = exif.get(key) if key is not None else None
            if val:
                parts.append(f"{tag}: {val}")
        self.exif_hint.setText("\n".join(parts) if parts else "EXIF-данные есть, но пустые")

        try:
            gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
            lat = self._gps_value(gps.get(2), gps.get(1))
            lon = self._gps_value(gps.get(4), gps.get(3))
            if lat is not None and lon is not None:
                self.location_label.setText(
                    f"Папка: {os.path.dirname(path)}\nGPS: {lat:.5f}, {lon:.5f}"
                )
        except Exception:
            pass

    @staticmethod
    def _gps_value(value, ref):
        try:
            v = float(value[0]) + float(value[1]) / 60 + float(value[2]) / 3600
            if isinstance(ref, str) and ref.upper() in ("S", "W"):
                v = -v
            return v
        except Exception:
            return None

    def _show_rating(self, stars: int):
        for i, btn in enumerate(self._star_buttons, start=1):
            btn.setChecked(i <= stars)
        self.rating_label.setText(f"{stars} из 10" if stars else "без оценки")

    def _current_rating(self) -> int:
        catalog = getattr(self.model, "catalog", None)
        if catalog is None or not self._current_path:
            return 0
        try:
            return int(catalog.rating_for_photo(self._current_path))
        except Exception:
            logger.debug("rating read failed", exc_info=True)
            return 0

    def _on_star_clicked(self, stars: int):
        if stars == self._current_rating():
            stars = 0  # повторный клик по той же звезде снимает оценку
        catalog = getattr(self.model, "catalog", None)
        if catalog is None or not self._current_path:
            return
        try:
            catalog.set_rating(self._current_path, stars)
        except Exception:
            logger.warning("rating write failed", exc_info=True)
            return
        self._show_rating(stars)
        self.ratingChanged.emit()
        self.model.dataChanged.emit(
            self.model.index(self._pos, 0), self.model.index(self._pos, 0)
        )

    def _rotate(self, steps: int):
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        if self._undo_stack is not None:
            self._undo_stack.push(RotateCommand(90 * steps))
            rot = self._undo_stack.state["rotation"]
            self._rotations[path] = rot
            self._rot_bases[path] = rot
            self._rot_fines[path] = 0.0
            self.view.setRotation(rot)
            self._suppress_angle = True
            self.angle_spin.setValue(0.0)
            self._suppress_angle = False
            return
        base = (self._rot_bases.get(path, 0.0) + 90 * steps) % 360
        self._rot_bases[path] = base
        fine = self._rot_fines.get(path, 0.0)
        rot = (base + fine) % 360
        self._rotations[path] = rot
        self.view.setRotation(rot)
        self._suppress_angle = True
        self.angle_spin.setValue(fine)
        self._suppress_angle = False

    def _on_angle_changed(self, value: float):
        if self._suppress_angle:
            return
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        fine = value
        self._rot_fines[path] = fine
        base = self._rot_bases.get(path, 0.0)
        rot = (base + fine) % 360
        self._rotations[path] = rot
        self.view.setRotation(rot)

    def _flip_h(self):
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        if self._undo_stack is not None:
            self._undo_stack.push(FlipCommand("h"))
            fh = self._undo_stack.state["flip_h"]
            fv = self._undo_stack.state["flip_v"]
            self._flips[path] = (fh, fv)
            self.view.setFlip(fh, fv)
            return
        fh, fv = self._flips.get(path, (False, False))
        fh = not fh
        self._flips[path] = (fh, fv)
        self.view.setFlip(fh, fv)

    def _flip_v(self):
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        if self._undo_stack is not None:
            self._undo_stack.push(FlipCommand("v"))
            fh = self._undo_stack.state["flip_h"]
            fv = self._undo_stack.state["flip_v"]
            self._flips[path] = (fh, fv)
            self.view.setFlip(fh, fv)
            return
        fh, fv = self._flips.get(path, (False, False))
        fv = not fv
        self._flips[path] = (fh, fv)
        self.view.setFlip(fh, fv)

    def _toggle_crop(self):
        if self.view.inCropMode():
            self.view.cancelCrop()
        else:
            self.view.enterCropMode()
            self._update_crop_buttons(True)

    def _on_crop_applied(self, rect: QRectF):
        photo = self._current_photo()
        if photo is not None:
            # масштабируем из proxy-координат в оригинальные
            if self._proxy_scale and self._proxy_scale != 1.0:
                rect = QRectF(rect.x() * self._proxy_scale, rect.y() * self._proxy_scale,
                              rect.width() * self._proxy_scale, rect.height() * self._proxy_scale)
            if self._undo_stack is not None:
                self._undo_stack.push(CropCommand(rect))
                self._crops[photo["path"]] = self._undo_stack.state["crop"]
            else:
                self._crops[photo["path"]] = rect
        self._update_crop_buttons(False)

    def _on_crop_cancelled(self):
        self._update_crop_buttons(False)

    def _update_crop_buttons(self, in_crop: bool):
        self.crop_apply_btn.setEnabled(in_crop)
        self.crop_cancel_btn.setEnabled(in_crop)
        if in_crop:
            self.crop_btn.setText(t('ui_1eee783442b4', "Выделите область"))
        else:
            self.crop_btn.setText(t('ui_ff8beb6ca8a0', "Выделить область"))

    def _apply_changes(self):
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        rotation = self._rotations.get(path, 0.0) % 360
        flip_h, flip_v = self._flips.get(path, (False, False))
        crop = self._crops.get(path)
        if rotation == 0.0 and not flip_h and not flip_v and crop is None:
            return
        crop_tuple = (
            (crop.x(), crop.y(), crop.width(), crop.height())
            if crop is not None
            else None
        )
        if self._proxy_path and os.path.exists(self._proxy_path):
            try:
                os.remove(self._proxy_path)
            except OSError:
                pass
            self._proxy_path = None

        try:
            from app.imaging import write_xmp_sidecar
            write_xmp_sidecar(path, rotation, flip_h, flip_v, crop_tuple)
        except Exception:
            logger.debug("xmp sidecar failed", exc_info=True)
        self.apply_btn.setEnabled(False)
        self._export_thread = _ExportThread(path, rotation, flip_h, flip_v, crop_tuple)
        self._export_thread.done.connect(self._on_export_done)
        self._export_thread.failed.connect(self._on_export_failed)
        self._export_thread.cancelled.connect(self._on_export_cancelled)
        self._export_thread.start()

    def _on_export_done(self, src_path, new_path, w, h):
        # состояние правок сбрасываем у ИСХОДНОГО файла: пользователь мог
        # уйти на другое фото, пока шёл экспорт
        current = self._current_photo()
        if src_path:
            self._rotations.pop(src_path, None)
            self._rot_bases.pop(src_path, None)
            self._rot_fines.pop(src_path, None)
            self._flips.pop(src_path, None)
            self._crops.pop(src_path, None)
            self._undo_stacks.pop(src_path, None)
            # _undo_stack относится к ТЕКУЩЕМУ фото, а не к экспортированному.
            # Без этой проверки чужой экспорт обнулял стек правок того фото,
            # на которое пользователь перешёл во время ожидания.
            if current is not None and current.get("path") == src_path:
                self._undo_stack = None
        self.apply_btn.setEnabled(True)
        if current is not None and current.get("path") == src_path:
            self._suppress_angle = True
            self.angle_spin.setValue(0.0)
            self._suppress_angle = False
            self.view.load(new_path)
        self.photoEdited.emit(new_path)

    def _on_export_failed(self, msg):
        self.apply_btn.setEnabled(True)
        logger.debug("export failed: %s", msg)

    def _on_export_cancelled(self):
        self.apply_btn.setEnabled(True)

    def _discard_changes(self):
        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        self._rotations.pop(path, None)
        self._rot_bases.pop(path, None)
        self._rot_fines.pop(path, None)
        self._flips.pop(path, None)
        self._crops.pop(path, None)
        self._undo_stacks.pop(path, None)
        self._undo_stack = None
        self._suppress_angle = True
        self.angle_spin.setValue(0.0)
        self._suppress_angle = False
        self.view.load(path)

    def _reveal_in_explorer(self):
        import os
        import subprocess
        import sys

        photo = self._current_photo()
        if photo is None:
            return
        path = photo["path"]
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices

            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def _on_model_reset(self):
        path = self._current_path
        self.strip.clear()
        self._pos = -1
        if path is None:
            return
        pos = self.model.indexOfPath(path)
        if pos >= 0 and self._ensure_loaded(pos):
            self._load(pos)
            self._sync_strip()
            return
        self.backRequested.emit()

    def _sync_strip(self):
        photos = self.model.photoList()
        count = len(photos)
        if self.strip.count() != min(count, 9) or not self._strip_positions or self._pos not in self._strip_positions:
            self._rebuild_strip()
        else:
            idx = self._strip_positions.index(self._pos) if self._pos in self._strip_positions else 0
            self.strip.setCurrentRow(idx)

    def _rebuild_strip(self):
        self.strip.clear()
        self._strip_positions = []
        photos = self.model.photoList()
        count = len(photos)
        if count == 0:
            return
        pos = max(0, min(self._pos, count - 1))
        start = pos
        if start + 9 > count:
            start = max(0, count - 9)
        end = min(count, start + 9)
        for i in range(start, end):
            photo = photos[i]
            pm = self.model.thumbPixmap(photo["path"])
            icon = None
            if pm is not None and not pm.isNull():
                icon = QIcon(self._strip_pixmap(pm))
            self.strip.addPhoto(icon, photo["name"])
            self._strip_positions.append(i)
        if 0 <= pos - start < self.strip.count():
            self.strip.setCurrentRow(pos - start)

    def _on_model_data_changed(self, topLeft, bottomRight, _roles):
        rows = self.model.photoRows()
        for row in range(topLeft.row(), bottomRight.row() + 1):
            if row in rows:
                self._update_strip_icon(rows.index(row))
        # после догрузки страницы «вправо» мог появиться следующий фото
        self._update_nav_buttons()

    def _update_strip_icon(self, pos: int):
        if pos not in self._strip_positions:
            return
        strip_idx = self._strip_positions.index(pos)
        if not (0 <= strip_idx < self.strip.count()):
            return
        photos = self.model.photoList()
        if not (0 <= pos < len(photos)):
            return
        pm = self.model.thumbPixmap(photos[pos]["path"])
        if pm is not None and not pm.isNull():
            self.strip.setIcon(strip_idx, QIcon(self._strip_pixmap(pm)))

    @staticmethod
    def _strip_pixmap(pm: QPixmap) -> QPixmap:
        return pm.scaled(
            STRIP_ICON,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )