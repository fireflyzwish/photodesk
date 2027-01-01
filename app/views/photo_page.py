import hashlib
import logging
import os
import random
import tempfile

from PySide6.QtCore import (
    QObject,
    QPointF,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import QIcon, QPainter, QPen, QPixmap
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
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
from app.ui.video_icons import icon_size, video_icon
from app.views.photo_view import PhotoGraphicsView
from app.views.tags import TagsDialog
from app.views.thumb_strip import STRIP_ICON, ThumbStrip
from app.views.video_player import RepeatMode, VideoPlayer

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


def _video_button_style(active: bool = False, mode: bool = False) -> str:
    """Стиль иконочных кнопок плеера; режимные — с акцентной рамкой."""
    pal = theme.current()
    if mode and active:
        border = f"2px solid {pal['accent']}"
        background = pal["thumb_checked_bg"]
    elif mode:
        border = f"1px solid {pal['btn_border']}"
        background = pal["btn_bg"]
    else:
        border = f"1px solid {pal['btn_border']}"
        background = pal["btn_bg"]
    return f"""
        QPushButton {{
            background: {background};
            border: {border};
            border-radius: 8px;
            padding: 0px;
        }}
        QPushButton:hover {{
            background: {pal['btn_hover']};
            border-color: {pal['accent']};
        }}
        QPushButton:pressed {{ background: {pal['accent']}; }}
    """


class CollapsibleSplitter(QSplitter):
    """Сплиттер с независимым сворачиванием левой и правой панелей.

    Сворачиваемая панель не обязана схлопываться в 0: ей можно задать
    ``collapsed_width`` (например, узкую полосу с кнопкой возврата), чтобы
    кнопка «развернуть» оставалась видимой у края окна.
    """

    def __init__(self, orientation, parent=None):
        super().__init__(orientation, parent)
        self._left_collapsed = False
        self._right_collapsed = False
        self._side_mins: dict[int, int] = {}
        self._side_saved: dict[int, int] = {}
        self._collapsed_widths: dict[int, int] = {}

    def addWidget(self, widget):
        idx = self.count()
        if idx in (0, 2):
            self._side_mins[idx] = widget.minimumWidth()
            self._side_saved[idx] = widget.minimumWidth() or 300
        super().addWidget(widget)

    def set_collapsed_width(self, index: int, width: int):
        """Ширина свёрнутой панели (0 — полностью скрыть)."""
        self._collapsed_widths[index] = max(0, int(width))

    def is_collapsed(self, index: int) -> bool:
        return self._left_collapsed if index == 0 else self._right_collapsed

    def _mark_collapsed(self, index: int, collapsed: bool):
        if index == 0:
            self._left_collapsed = collapsed
        else:
            self._right_collapsed = collapsed

    def _toggle_panel(self, index: int):
        if self.count() < 2:
            return
        sizes = list(self.sizes())
        if index >= len(sizes):
            return
        widget = self.widget(index)
        if widget is None:
            return
        if self.is_collapsed(index):
            # вернуть минимальную ширину ДО setSizes, иначе размер
            # останется нулевым и панель не откроется обратно
            widget.setMinimumWidth(self._side_mins.get(index, 0))
            target = max(1, self._side_saved.get(index, 300))
            delta = target - sizes[index]
            sizes[index] = target
            center = 1 if len(sizes) > 1 else index
            if center != index:
                sizes[center] = max(0, sizes[center] - delta)
            self.setSizes(sizes)
            self._mark_collapsed(index, False)
        else:
            if sizes[index] > 0:
                self._side_saved[index] = sizes[index]
            collapsed_w = max(0, self._collapsed_widths.get(index, 0))
            if sizes[index] > 0:
                collapsed_w = min(collapsed_w, max(0, sizes[index] - 1))
            freed = sizes[index] - collapsed_w
            widget.setMinimumWidth(collapsed_w)
            sizes[index] = collapsed_w
            center = 1 if len(sizes) > 1 else index
            if center != index:
                sizes[center] += freed
            self.setSizes(sizes)
            self._mark_collapsed(index, True)

    def _toggle_left(self):
        self._toggle_panel(0)

    def _toggle_right(self):
        if self.count() >= 2:
            self._toggle_panel(self.count() - 1)

    def set_panel_collapsed(self, index: int, collapsed: bool):
        if self.is_collapsed(index) != bool(collapsed):
            self._toggle_panel(index)

    def set_left_collapsed(self, collapsed: bool):
        self.set_panel_collapsed(0, collapsed)

    def set_right_collapsed(self, collapsed: bool):
        self.set_panel_collapsed(max(0, self.count() - 1), collapsed)


# Backward-compatible alias: older tests/patches reference _ExportThread.
from app.views.photo_export import PhotoExportThread as _ExportThread


class PhotoPage(QWidget):
    backRequested = Signal()
    currentIndexChanged = Signal(int)
    photoEdited = Signal(str)
    ratingChanged = Signal()
    tagsChanged = Signal(str)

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
        self._pending_reset_pos: int | None = None
        self._pending_shuffle_load = False
        # Состояние воспроизведения: режим повтора и перемешивание независимы.
        self._repeat_mode = RepeatMode.Off
        self._shuffle_enabled = False
        self._shuffle_queue: list[int] = []
        self._shuffle_history: list[int] = []
        self._shuffle_cycle_started = False
        self._video_muted = True
        self._video_volume = 80
        self._suppress_eof = False
        self._handling_eof = False
        self._user_stopped = False
        # Снимок удаляемого элемента: индекс в списке до удаления.
        self._deleted_index: int | None = None
        self._deleted_path: str | None = None

        # --- TOP BAR ---
        top = QWidget()
        # ссылка нужна _toggle_fullscreen (F11): раньше top был локальной
        # переменной и полноэкранный режим падал с AttributeError
        self.top = top
        top.setObjectName("editTop")
        top_l = QHBoxLayout(top)
        top_l.setContentsMargins(12, 8, 12, 8)
        top_l.setSpacing(8)

        self.back_btn = PushButton(t("photo_back", "← К библиотеке"))
        self.back_btn.clicked.connect(self.backRequested)
        top_l.addWidget(self.back_btn)

        # Navigation buttons will be placed next to the thumb strip
        self.strip = ThumbStrip()
        self.strip.photoChosen.connect(self._on_strip_chosen)
        self.strip.stepRequested.connect(self.navigate)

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
        self.player.playbackStateChanged.connect(self._on_playback_state_changed)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)

        # --- LEFT PANEL (EDITING) ---
        panel = QWidget()
        panel.setObjectName("editPanel")
        panel_l = QVBoxLayout(panel)
        panel_l.setContentsMargins(12, 12, 12, 12)
        panel_l.setSpacing(8)

        self.left_header = QWidget()
        self.left_header.setObjectName("panelHeader")
        tools_head = QHBoxLayout(self.left_header)
        tools_head.setContentsMargins(12, 8, 8, 4)
        tools_head.setSpacing(6)
        tools_title = QLabel(t('ui_29f74d4302a6', "Редактирование"))
        tools_title.setObjectName("panelTitle")
        tools_head.addWidget(tools_title)
        tools_head.addStretch(1)
        self.hide_left_btn = QPushButton("‹")
        self.hide_left_btn.setObjectName("panelCollapseBtn")
        self.hide_left_btn.setFixedSize(28, 24)
        self.hide_left_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hide_left_btn.setToolTip(t("hide_edit_panel", "Скрыть панель редактирования"))
        self.hide_left_btn.clicked.connect(lambda: self._set_panel_collapsed(0, True))
        tools_head.addWidget(self.hide_left_btn)

        # --- Rotate 90 ---
        rot_title = CaptionLabel(t("edit_rotate", "Поворот"))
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
        flip_title = CaptionLabel(t("edit_flip", "Отражение"))
        panel_l.addWidget(flip_title)
        flip_row = QHBoxLayout()
        flip_row.setSpacing(6)
        self.flip_h_btn = PushButton(t("edit_flip_h", "↔ По гориз."))
        self.flip_h_btn.clicked.connect(self._flip_h)
        self.flip_v_btn = PushButton(t("edit_flip_v", "↕ По верт."))
        self.flip_v_btn.clicked.connect(self._flip_v)
        for b in (self.flip_h_btn, self.flip_v_btn):
            b.setMinimumHeight(34)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        flip_row.addWidget(self.flip_h_btn)
        flip_row.addWidget(self.flip_v_btn)
        panel_l.addLayout(flip_row)

        # --- Crop ---
        crop_title = CaptionLabel(t("edit_crop", "Обрезка"))
        panel_l.addWidget(crop_title)
        self.crop_btn = PushButton(t("crop_select", "Выделить область"))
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
            (t("crop_border", "Граница"), self.crop_border_spin),
            (t("crop_sections", "Секции"), self.crop_sections_spin),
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

        self.crop_apply_btn = PushButton(t("apply", "Применить"))
        self.crop_apply_btn.setEnabled(False)
        self.crop_apply_btn.clicked.connect(self.view.applyCrop)
        panel_l.addWidget(self.crop_apply_btn)

        self.crop_cancel_btn = PushButton(t("cancel", "Отмена"))
        self.crop_cancel_btn.setEnabled(False)
        self.crop_cancel_btn.clicked.connect(self.view.cancelCrop)
        panel_l.addWidget(self.crop_cancel_btn)

        # --- RIGHT PANEL (INFORMATION) ---
        info_panel = QWidget()
        info_panel.setObjectName("infoPanel")
        info_l = QVBoxLayout(info_panel)
        info_l.setContentsMargins(12, 12, 12, 12)
        info_l.setSpacing(8)

        self.right_header = QWidget()
        self.right_header.setObjectName("panelHeader")
        info_head = QHBoxLayout(self.right_header)
        info_head.setContentsMargins(12, 8, 8, 4)
        info_head.setSpacing(6)
        info_title = QLabel(t('ui_e2a01094ae60', "Информация"))
        info_title.setObjectName("panelTitle")
        info_head.addWidget(info_title)
        info_head.addStretch(1)
        self.hide_right_btn = QPushButton("›")
        self.hide_right_btn.setObjectName("panelCollapseBtn")
        self.hide_right_btn.setFixedSize(28, 24)
        self.hide_right_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hide_right_btn.setToolTip(t("hide_info_panel", "Скрыть информационную панель"))
        self.hide_right_btn.clicked.connect(lambda: self._set_panel_collapsed(2, True))
        info_head.addWidget(self.hide_right_btn)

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
        info_l.addWidget(CaptionLabel(t("photo_tags", "Теги")))
        self.tags_label = CaptionLabel("—")
        self.tags_label.setWordWrap(True)
        info_l.addWidget(self.tags_label)
        self.tags_btn = PushButton(t("photo_tags_btn", "Теги…"))
        self.tags_btn.clicked.connect(self._open_tags_dialog_current)
        info_l.addWidget(self.tags_btn)

        # --- Оценка 1..10 ---
        rating_head = QHBoxLayout()
        rating_head.setContentsMargins(0, 0, 0, 0)
        rating_head.addWidget(CaptionLabel(t("rating", "Оценка")))
        self.rating_label = CaptionLabel(t("prop_no_rating", "без оценки"))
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
            star.setToolTip(t("star_tooltip", "{n} из 10 (повторный клик снимает оценку)").format(n=n))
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

        info_l.addWidget(CaptionLabel(t("photo_location", "Расположение")))
        self.location_label = CaptionLabel("—")
        self.location_label.setWordWrap(True)
        info_l.addWidget(self.location_label)

        info_l.addWidget(CaptionLabel(t("photo_metadata", "Метаданные")))
        self.path_label = CaptionLabel("")
        self.path_label.setWordWrap(True)
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        info_l.addWidget(self.path_label)

        info_l.addStretch(1)

        panel_l.addStretch(1)

        self.reveal_btn = PushButton(t("photo_reveal", "В проводнике"))
        self.reveal_btn.clicked.connect(self._reveal_in_explorer)
        panel_l.addWidget(self.reveal_btn)

        self.undo_btn = PushButton(t("photo_undo", "Отменить"))
        self.undo_btn.clicked.connect(self._undo)
        panel_l.addWidget(self.undo_btn)

        self.apply_btn = PushButton(t("photo_apply", "Применить изменения"))
        self.apply_btn.setObjectName("applyBtn")
        self.apply_btn.clicked.connect(self._apply_changes)
        panel_l.addWidget(self.apply_btn)

        self.discard_btn = PushButton(t("photo_discard", "Сбросить"))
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

        # Узкие полосы возврата: остаются видимыми, когда панель скрыта.
        # Без них кнопка «развернуть» уезжала за край окна вместе с ручкой.
        self.left_rail_btn = QPushButton("›")
        self.left_rail_btn.setObjectName("panelRailBtn")
        self.left_rail_btn.setFixedWidth(28)
        self.left_rail_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.left_rail_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.left_rail_btn.setToolTip(t("show_edit_panel", "Показать панель редактирования"))
        self.left_rail_btn.clicked.connect(lambda: self._set_panel_collapsed(0, False))
        self.left_rail_btn.hide()

        self.right_rail_btn = QPushButton("‹")
        self.right_rail_btn.setObjectName("panelRailBtn")
        self.right_rail_btn.setFixedWidth(28)
        self.right_rail_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.right_rail_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.right_rail_btn.setToolTip(t("show_info_panel", "Показать информационную панель"))
        self.right_rail_btn.clicked.connect(lambda: self._set_panel_collapsed(2, False))
        self.right_rail_btn.hide()

        # Фиксированные шапки с кнопками скрытия живут НАД прокруткой:
        # при прокрутке кнопка не уезжает и не прижимается к скроллбару.
        self.left_column = QWidget()
        left_col_l = QVBoxLayout(self.left_column)
        left_col_l.setContentsMargins(0, 0, 0, 0)
        left_col_l.setSpacing(0)
        left_col_l.addWidget(self.left_header)
        left_col_l.addWidget(panel_scroll, 1)

        self.left_wrap = QWidget()
        self.left_wrap.setObjectName("leftPanelWrap")
        self.left_wrap.setMinimumWidth(300)
        left_wrap_l = QHBoxLayout(self.left_wrap)
        left_wrap_l.setContentsMargins(0, 0, 0, 0)
        left_wrap_l.setSpacing(0)
        left_wrap_l.addWidget(self.left_column, 1)
        left_wrap_l.addWidget(self.left_rail_btn)

        self.right_column = QWidget()
        right_col_l = QVBoxLayout(self.right_column)
        right_col_l.setContentsMargins(0, 0, 0, 0)
        right_col_l.setSpacing(0)
        right_col_l.addWidget(self.right_header)
        right_col_l.addWidget(info_scroll, 1)

        self.right_wrap = QWidget()
        self.right_wrap.setObjectName("rightPanelWrap")
        self.right_wrap.setMinimumWidth(300)
        right_wrap_l = QHBoxLayout(self.right_wrap)
        right_wrap_l.setContentsMargins(0, 0, 0, 0)
        right_wrap_l.setSpacing(0)
        right_wrap_l.addWidget(self.right_rail_btn)
        right_wrap_l.addWidget(self.right_column, 1)

        body = CollapsibleSplitter(Qt.Orientation.Horizontal)
        self._body = body
        body.addWidget(self.left_wrap)
        body.addWidget(self._view_stack)
        body.addWidget(self.right_wrap)
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setStretchFactor(2, 0)
        # обе боковые панели можно схлопнуть; центральное фото — нет.
        # Свёрнутая панель оставляет 32px под полосу возврата.
        body.setCollapsible(0, True)
        body.setCollapsible(1, False)
        body.setCollapsible(2, True)
        body.set_collapsed_width(0, 32)
        body.set_collapsed_width(2, 32)
        body.setSizes([300, 700, 300])
        from PySide6.QtCore import QTimer

        QTimer.singleShot(0, self._restore_panel_state)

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

        # Control row: иконочные кнопки плеера и режимов воспроизведения.
        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        ctrl_row.addStretch(1)

        self.play_pause_btn = QPushButton()
        self.play_pause_btn.setObjectName("videoPlayPauseBtn")
        self.play_pause_btn.setCheckable(True)
        self.play_pause_btn.setFixedSize(40, 36)
        self.play_pause_btn.setIconSize(icon_size(18))
        self.play_pause_btn.clicked.connect(self._on_play_pause_clicked)
        # Совместимость: старые имена указывают на ту же toggle-кнопку.
        self.play_btn = self.play_pause_btn
        self.pause_btn = self.play_pause_btn

        self.stop_btn = QPushButton()
        self.stop_btn.setObjectName("videoStopBtn")
        self.stop_btn.setFixedSize(40, 36)
        self.stop_btn.setIconSize(icon_size(18))
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        self.stop_btn.setToolTip(t("video_stop", "Стоп"))

        # Ручной переход к соседнему файлу прямо из панели видео.
        self.video_prev_btn = QPushButton()
        self.video_prev_btn.setObjectName("videoPrevBtn")
        self.video_prev_btn.setFixedSize(40, 36)
        self.video_prev_btn.setIconSize(icon_size(18))
        self.video_prev_btn.setToolTip(t("video_prev_file", "Предыдущий файл"))
        self.video_prev_btn.clicked.connect(lambda: self.navigate(-1))

        self.video_next_btn = QPushButton()
        self.video_next_btn.setObjectName("videoNextBtn")
        self.video_next_btn.setFixedSize(40, 36)
        self.video_next_btn.setIconSize(icon_size(18))
        self.video_next_btn.setToolTip(t("video_next_file", "Следующий файл"))
        self.video_next_btn.clicked.connect(lambda: self.navigate(1))

        self.repeat_one_btn = self._make_video_mode_button(
            "videoRepeatOneBtn", "repeat-one",
            "video_repeat_one_tip", "Повторять один файл",
        )
        self.repeat_one_btn.clicked.connect(self._on_repeat_one_clicked)
        self.repeat_all_btn = self._make_video_mode_button(
            "videoRepeatAllBtn", "repeat-all",
            "video_repeat_all_tip", "Повторять плейлист по кругу",
        )
        self.repeat_all_btn.clicked.connect(self._on_repeat_all_clicked)
        self.shuffle_btn = self._make_video_mode_button(
            "videoShuffleBtn", "shuffle",
            "video_shuffle_tip", "В случайном порядке",
        )
        self.shuffle_btn.clicked.connect(self._on_shuffle_clicked)

        self.mute_btn = QPushButton()
        self.mute_btn.setObjectName("videoMuteBtn")
        self.mute_btn.setCheckable(True)
        self.mute_btn.setFixedSize(40, 36)
        self.mute_btn.setIconSize(icon_size(18))
        self.mute_btn.setChecked(self._video_muted)
        self.mute_btn.toggled.connect(self._on_mute_toggled)

        for btn in (
            self.play_pause_btn, self.video_prev_btn, self.stop_btn,
            self.video_next_btn, self.repeat_one_btn,
            self.repeat_all_btn, self.shuffle_btn, self.mute_btn,
        ):
            ctrl_row.addWidget(btn)

        vol_label = QLabel(t('ui_621777004a1a', "Громкость"))
        ctrl_row.addWidget(vol_label)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(self._video_volume)
        self.volume_slider.setFixedWidth(120)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        ctrl_row.addWidget(self.volume_slider)
        ctrl_row.addStretch(1)
        vc_root.addLayout(ctrl_row)
        layout.addWidget(self.video_controls)
        self.video_controls.hide()
        self._sync_mode_buttons()
        self._update_video_control_icons()
        self._update_video_control_styles()
        self._sync_play_pause_button(False)

        self.model.modelReset.connect(self._on_model_reset)
        self.model.rowsInserted.connect(self._on_rows_inserted)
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

    def _playlist_count(self) -> int:
        if self.model is None:
            return 0
        total = int(self.model.totalCount() or 0)
        if total <= 0:
            total = int(self.model.photoCount() or 0)
        return max(0, total)

    def _update_nav_buttons(self):
        """Упёрлись в начало/конец ленты — приглушаем соответствующую стрелку.

        В режиме RepeatAll ручные стрелки ходят по кругу и остаются активными.
        """
        count = self._playlist_count()
        wrap = self._repeat_mode == RepeatMode.All and count > 1
        prev_enabled = self._pos > 0 or wrap
        next_enabled = (0 <= self._pos < count - 1) or wrap
        if self._shuffle_enabled and count > 1:
            # В перемешивании порядок задаёт очередь, а не номер позиции:
            # назад есть куда идти всегда (история/случайный выбор), вперёд —
            # пока в очереди есть невыбранные (или RepeatAll запустит новый круг).
            prev_enabled = True
            next_enabled = (
                not self._shuffle_cycle_started
                or bool(self._shuffle_queue)
                or self._repeat_mode == RepeatMode.All
            )
        buttons = (
            (self.prev_btn, prev_enabled),
            (self.next_btn, next_enabled),
            (getattr(self, "video_prev_btn", None), prev_enabled),
            (getattr(self, "video_next_btn", None), next_enabled),
        )
        changed = False
        for btn, enabled in buttons:
            if btn is not None and btn.isEnabled() != enabled:
                btn.setEnabled(enabled)
                changed = True
        if changed:
            self._apply_nav_style()

    def applyTheme(self):
        """Перечитать палитру темы (фон просмотрщика и иконки стрелок)."""
        self.view.setBackgroundBrush(theme.color("viewer_bg"))
        self._apply_nav_style()
        self._update_video_control_icons()
        self._update_video_control_styles()

    def _set_panel_collapsed(self, index: int, collapsed: bool):
        """Скрыть/показать левую (0) или правую (2) панель просмотрщика."""
        body = getattr(self, "_body", None)
        if body is None:
            return
        if index == 0:
            self.left_column.setVisible(not collapsed)
            self.left_rail_btn.setVisible(collapsed)
            key = "viewer/left_panel_collapsed"
        else:
            self.right_column.setVisible(not collapsed)
            self.right_rail_btn.setVisible(collapsed)
            key = "viewer/right_panel_collapsed"
        body.set_panel_collapsed(index, collapsed)
        try:
            from app.config import settings

            settings().setValue(key, bool(collapsed))
        except Exception:
            logger.debug("не удалось сохранить состояние панели", exc_info=True)

    def _restore_panel_state(self):
        """Вернуть свёрнутость панелей, сохранённую в прошлой сессии."""
        try:
            from app.config import as_bool, settings

            cfg = settings()
            self._set_panel_collapsed(
                0, as_bool(cfg.value("viewer/left_panel_collapsed", False), False)
            )
            self._set_panel_collapsed(
                2, as_bool(cfg.value("viewer/right_panel_collapsed", False), False)
            )
        except Exception:
            logger.debug("не удалось восстановить состояние панелей", exc_info=True)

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
        """Остановить и выгрузить видео, сохранив звук и режимы."""
        self._suppress_eof = True
        try:
            self.video_player.stop()
        finally:
            self._suppress_eof = False
        self._seeking = False
        self._handling_eof = False
        self._reset_seek_ui(0)
        self._sync_play_pause_button(False)

    def open(self, index: int):
        """Открыть фото по номеру строки модели (переводится в позицию фото)."""
        self._pending_reset_pos = None
        self._deleted_index = None
        self._deleted_path = None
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
        if pos < 0:
            return False
        while pos >= self.model.photoCount() and self.model.canFetchMore():
            before = self.model.photoCount()
            in_flight = bool(getattr(self.model, "_fetch_inflight", False))
            if in_flight:
                break
            self.model.fetchMore()
            if self.model.photoCount() == before:
                # Асинхронная загрузка ещё идёт (или источник кончился):
                # не крутимся бесконечно в ожидании следующей страницы.
                break
        return 0 <= pos < self.model.photoCount()

    def navigate(self, delta: int):
        """Ручной переход к соседнему файлу в текущем плейлисте.

        В RepeatAll список замкнут по кругу; остальные режимы не ломаются.
        При включённом Shuffle ручной переход идёт по перемешанной очереди
        (вперёд — следующая случайная позиция, назад — история переходов),
        а не по порядку номеров.
        """
        self._pending_reset_pos = None
        self._pending_shuffle_load = False
        count = self._playlist_count()
        if count <= 0 or self._pos < 0:
            return
        cur = self._pos
        if self._shuffle_enabled and count > 1:
            if delta > 0:
                new_pos = self._next_shuffle_position(count)
                if new_pos is None:
                    self._update_nav_buttons()
                    return
                if new_pos == cur:
                    return
                if not self._ensure_loaded(new_pos):
                    if self.model.canFetchMore():
                        self._pending_reset_pos = new_pos
                        self._pending_shuffle_load = True
                        self.model.fetchMore()
                    return
                self._remember_shuffle_position(cur)
                self._load(new_pos, from_auto=True)
                return
            new_pos = self._prev_shuffle_position(count)
            if new_pos is None:
                self._update_nav_buttons()
                return
            if new_pos == cur:
                return
            if not self._ensure_loaded(new_pos):
                if self.model.canFetchMore():
                    self._pending_reset_pos = new_pos
                    self._pending_shuffle_load = True
                    self.model.fetchMore()
                return
            self._load(new_pos, from_auto=True)
            return
        new_pos = cur + delta
        if self._repeat_mode == RepeatMode.All and count > 1:
            new_pos %= count
        if not (0 <= new_pos < count):
            self._update_nav_buttons()
            return
        if new_pos == cur:
            return
        if not self._ensure_loaded(new_pos):
            if self.model.canFetchMore():
                self._pending_reset_pos = new_pos
                self.model.fetchMore()
            return
        self._load(new_pos)

    def _toggle_fullscreen(self):
        w = self.window()
        if w.isFullScreen():
            w.showNormal()
            self.top.show()
            self.left_wrap.show()
            self.right_wrap.show()
            # восстановить внутреннюю видимость с учётом свёрнутых панелей
            self._set_panel_collapsed(0, self._body.is_collapsed(0))
            self._set_panel_collapsed(2, self._body.is_collapsed(2))
            # безусловный show() оставлял полосу видеоуправления поверх фото
            self.video_controls.setVisible(
                getattr(self, "_vc_before_fullscreen", False)
            )
        else:
            self._vc_before_fullscreen = self.video_controls.isVisible()
            w.showFullScreen()
            self.top.hide()
            self.left_wrap.hide()
            self.right_wrap.hide()
            self.video_controls.hide()

    def _load(self, pos: int, *, from_auto: bool = False):
        if not from_auto:
            self._reset_shuffle_cycle()
        self._user_stopped = False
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
            self._apply_video_audio_state()
            self._reset_seek_ui(0)
            self._suppress_eof = True
            try:
                self.video_player.load(path)
            finally:
                self._suppress_eof = False
            self._sync_play_pause_button(True)
        else:
            self._view_stack.setCurrentWidget(self.view)
            self._stop_player()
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

        self._update_nav_buttons()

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

    def _make_video_mode_button(self, object_name: str, icon_name: str,
                                tip_key: str, tip_default: str) -> QPushButton:
        btn = QPushButton()
        btn.setObjectName(object_name)
        btn.setCheckable(True)
        btn.setFixedSize(40, 36)
        btn.setIconSize(icon_size(18))
        btn.setToolTip(t(tip_key, tip_default))
        btn.setProperty("videoModeIcon", icon_name)
        return btn

    # ------------------------------------------------------ режимы плеера
    @property
    def repeat_mode(self) -> RepeatMode:
        return self._repeat_mode

    @repeat_mode.setter
    def repeat_mode(self, mode) -> None:
        if isinstance(mode, str):
            key = mode.strip().lower()
            if key in ("repeat_one",):
                mode = RepeatMode.One
            elif key in ("repeat_all",):
                mode = RepeatMode.All
            else:
                try:
                    mode = RepeatMode(key)
                except ValueError:
                    mode = RepeatMode.Off
        if not isinstance(mode, RepeatMode):
            mode = RepeatMode.Off
        changed = mode != self._repeat_mode
        self._repeat_mode = mode
        if changed:
            self._reset_shuffle_cycle()
        self._sync_mode_buttons()
        self._update_video_control_icons()
        self._update_video_control_styles()
        self._update_nav_buttons()

    @property
    def shuffle_enabled(self) -> bool:
        return self._shuffle_enabled

    @shuffle_enabled.setter
    def shuffle_enabled(self, enabled: bool) -> None:
        value = bool(enabled)
        changed = value != self._shuffle_enabled
        self._shuffle_enabled = value
        if changed:
            self._reset_shuffle_cycle()
        self._sync_mode_buttons()
        self._update_video_control_icons()
        self._update_video_control_styles()

    def set_repeat_mode(self, mode) -> None:
        self.repeat_mode = mode

    def set_shuffle_enabled(self, enabled: bool) -> None:
        self.shuffle_enabled = enabled

    def _on_repeat_one_clicked(self, checked: bool):
        self.repeat_mode = RepeatMode.One if checked else RepeatMode.Off

    def _on_repeat_all_clicked(self, checked: bool):
        self.repeat_mode = RepeatMode.All if checked else RepeatMode.Off

    def _on_shuffle_clicked(self, checked: bool):
        self.shuffle_enabled = bool(checked)

    def _sync_mode_buttons(self) -> None:
        states = (
            (getattr(self, "repeat_one_btn", None), self._repeat_mode == RepeatMode.One),
            (getattr(self, "repeat_all_btn", None), self._repeat_mode == RepeatMode.All),
            (getattr(self, "shuffle_btn", None), self._shuffle_enabled),
        )
        for btn, active in states:
            if btn is None:
                continue
            btn.blockSignals(True)
            btn.setChecked(active)
            btn.blockSignals(False)

    def _update_video_control_icons(self) -> None:
        if not hasattr(self, "play_pause_btn"):
            return
        pal = theme.current()
        icon_color = pal["text"]
        muted = bool(self._video_muted)
        playing = self.play_pause_btn.isChecked()
        self.play_pause_btn.setIcon(
            video_icon("pause" if playing else "play", icon_color)
        )
        self.play_pause_btn.setToolTip(
            t("video_pause", "Пауза") if playing else t("video_play", "Старт")
        )
        self.stop_btn.setIcon(video_icon("stop", icon_color))
        self.stop_btn.setToolTip(t("video_stop", "Стоп"))
        if hasattr(self, "video_prev_btn"):
            self.video_prev_btn.setIcon(video_icon("prev", icon_color))
            self.video_prev_btn.setToolTip(t("video_prev_file", "Предыдущий файл"))
            self.video_next_btn.setIcon(video_icon("next", icon_color))
            self.video_next_btn.setToolTip(t("video_next_file", "Следующий файл"))
        self.mute_btn.setIcon(
            video_icon("mute" if muted else "volume", pal["accent"] if muted else icon_color)
        )
        self.mute_btn.setToolTip(
            t("video_unmute", "Включить звук") if muted else t("video_mute", "Выключить звук")
        )
        active_color = pal["accent"]
        inactive_color = pal["muted"]
        for btn, icon_name, active in (
            (self.repeat_one_btn, "repeat-one", self._repeat_mode == RepeatMode.One),
            (self.repeat_all_btn, "repeat-all", self._repeat_mode == RepeatMode.All),
            (self.shuffle_btn, "shuffle", self._shuffle_enabled),
        ):
            btn.setIcon(video_icon(icon_name, active_color if active else inactive_color))

    def _update_video_control_styles(self) -> None:
        if not hasattr(self, "play_pause_btn"):
            return
        base_style = _video_button_style()
        for btn in (
            self.play_pause_btn, self.stop_btn, self.mute_btn,
            self.video_prev_btn, self.video_next_btn,
        ):
            btn.setStyleSheet(base_style)
        for btn in (self.repeat_one_btn, self.repeat_all_btn, self.shuffle_btn):
            btn.setStyleSheet(_video_button_style(active=btn.isChecked(), mode=True))

    def _sync_play_pause_button(self, playing: bool) -> None:
        if not hasattr(self, "play_pause_btn"):
            return
        self.play_pause_btn.blockSignals(True)
        self.play_pause_btn.setChecked(bool(playing))
        self.play_pause_btn.blockSignals(False)
        self._update_video_control_icons()

    def _apply_video_audio_state(self) -> None:
        if hasattr(self, "mute_btn"):
            self.mute_btn.blockSignals(True)
            self.mute_btn.setChecked(bool(self._video_muted))
            self.mute_btn.blockSignals(False)
        if hasattr(self, "volume_slider") and self.volume_slider.value() != self._video_volume:
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(self._video_volume)
            self.volume_slider.blockSignals(False)
        self.video_player.set_volume(self._video_volume)
        self.video_player.set_muted(self._video_muted)
        self._update_video_control_icons()

    # -------------------------------------------------- перемешивание
    def _reset_shuffle_cycle(self) -> None:
        self._shuffle_queue = []
        self._shuffle_history = []
        self._shuffle_cycle_started = False

    def _remember_shuffle_position(self, pos: int) -> None:
        """Запомнить позицию для ручного «назад» в режиме перемешивания."""
        if pos >= 0 and (not self._shuffle_history or self._shuffle_history[-1] != pos):
            self._shuffle_history.append(pos)

    def _prev_shuffle_position(self, count: int) -> int | None:
        """Куда перейти назад при Shuffle: по истории, иначе случайно."""
        while self._shuffle_history:
            prev = self._shuffle_history.pop()
            if 0 <= prev < count and prev != self._pos:
                return prev
        if count <= 1:
            return 0 if self._repeat_mode == RepeatMode.All else None
        candidates = [i for i in range(count) if i != self._pos]
        return random.choice(candidates) if candidates else None

    def _start_shuffle_cycle(self, count: int) -> None:
        candidates = [i for i in range(count) if i != self._pos]
        random.shuffle(candidates)
        self._shuffle_queue = candidates
        self._shuffle_cycle_started = True

    def _pop_valid_shuffle_position(self, count: int) -> int | None:
        while self._shuffle_queue:
            nxt = self._shuffle_queue.pop(0)
            if 0 <= nxt < count and nxt != self._pos:
                return nxt
        return None

    def _next_shuffle_position(self, count: int) -> int | None:
        if count <= 1:
            # Один файл в плейлисте: Shuffle без круга останавливается,
            # с RepeatAll — корректно зацикливает тот же файл.
            return 0 if self._repeat_mode == RepeatMode.All else None
        if not self._shuffle_cycle_started:
            self._start_shuffle_cycle(count)
        nxt = self._pop_valid_shuffle_position(count)
        if nxt is not None:
            return nxt
        if self._repeat_mode == RepeatMode.All:
            self._start_shuffle_cycle(count)
            return self._pop_valid_shuffle_position(count)
        return None

    # ------------------------------------------------ управление плеером
    def _on_play_pause_clicked(self, checked: bool) -> None:
        if checked:
            self._user_stopped = False
            try:
                if self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                    self.player.setPosition(0)
            except Exception:
                pass
            self.player.play()
        else:
            self.player.pause()
        self._sync_play_pause_button(checked)

    def toggle_play_pause(self) -> None:
        """Переключить Play/Pause (кнопка и клавиша пробел)."""
        try:
            playing = (
                self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            )
        except Exception:
            playing = self.play_pause_btn.isChecked()
        if playing:
            self.player.pause()
            self._sync_play_pause_button(False)
        else:
            self._user_stopped = False
            try:
                if self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                    self.player.setPosition(0)
            except Exception:
                pass
            self.player.play()
            self._sync_play_pause_button(True)

    def _on_playback_state_changed(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._sync_play_pause_button(playing)

    def _on_stop_clicked(self) -> None:
        self.stop_playback()

    def stop_playback(self) -> None:
        """Кнопка Стоп: остановить, позиция 00:00, без автоперехода."""
        self._handling_eof = False
        self._user_stopped = True
        self._suppress_eof = True
        try:
            self.player.stop()
            try:
                self.player.setPosition(0)
            except Exception:
                pass
        finally:
            self._suppress_eof = False
        self._reset_seek_ui()
        self._sync_play_pause_button(False)

    def _on_media_status_changed(self, status) -> None:
        if (
            status == QMediaPlayer.MediaStatus.EndOfMedia
            and not self._suppress_eof
            and not self._handling_eof
        ):
            self._handle_end_of_media()

    def _handle_end_of_media(self) -> None:
        """Обработать окончание текущего видео согласно RepeatMode/Shuffle."""
        if self._handling_eof or self._suppress_eof or self._user_stopped:
            return
        if not self._current_path:
            return
        from app.imaging import is_video
        if not is_video(self._current_path):
            return
        self._handling_eof = True
        try:
            mode = self._repeat_mode
            if mode == RepeatMode.One:
                self._restart_current_video()
                return
            count = self._playlist_count()
            if count <= 0:
                self._on_natural_end()
                return
            next_pos: int | None
            if self._shuffle_enabled:
                next_pos = self._next_shuffle_position(count)
            elif mode == RepeatMode.All:
                next_pos = (self._pos + 1) % count if count > 1 else self._pos
            else:
                next_pos = self._pos + 1 if 0 <= self._pos < count - 1 else None
            if next_pos is None:
                self._on_natural_end()
            elif next_pos == self._pos:
                self._restart_current_video()
            elif self._ensure_loaded(next_pos):
                if self._shuffle_enabled:
                    self._remember_shuffle_position(self._pos)
                self._load(next_pos, from_auto=True)
            elif self.model.canFetchMore():
                self._pending_reset_pos = next_pos
                self._pending_shuffle_load = self._shuffle_enabled
                self.model.fetchMore()
            else:
                self._on_natural_end()
        finally:
            self._handling_eof = False

    def _on_end_of_media(self) -> None:
        """Псевдоним обработчика EOF для внешних вызовов/тестов."""
        self._handle_end_of_media()

    def _restart_current_video(self) -> None:
        if not self._current_path:
            return
        self._user_stopped = False
        self._reset_seek_ui(0)
        self._suppress_eof = True
        try:
            self.player.stop()
            self.player.setPosition(0)
            self.player.play()
        finally:
            self._suppress_eof = False
        self._sync_play_pause_button(True)

    def _on_natural_end(self) -> None:
        # Плейлист исчерпан: остаёмся на последнем кадре, не запускаем
        # следующий файл и не сбрасываем позицию (это делает только Стоп).
        self._sync_play_pause_button(False)

    def _reset_seek_ui(self, duration: int | None = None) -> None:
        self._seeking = False
        self.seek_slider.blockSignals(True)
        self.seek_slider.setValue(0)
        self.seek_slider.blockSignals(False)
        if duration is None:
            try:
                duration = int(self.player.duration())
            except Exception:
                duration = 0
        self._update_time_label(0, max(0, int(duration)))

    def _on_volume_changed(self, value: int):
        self._video_volume = max(0, min(100, int(value)))
        self.video_player.set_volume(self._video_volume)

    def _on_mute_toggled(self, checked: bool):
        self._video_muted = bool(checked)
        self.video_player.set_muted(self._video_muted)
        self._update_video_control_icons()

    # -------------------------------------------- удаление текущего файла
    def note_paths_deleted(self, paths) -> None:
        """Запомнить индекс текущего файла до удаления из модели."""
        if not paths or not self._current_path:
            return
        current = os.path.normpath(os.path.abspath(self._current_path))
        deleted = {
            os.path.normpath(os.path.abspath(str(p))) for p in paths if p
        }
        if current in deleted:
            self._deleted_index = self._pos
            self._deleted_path = self._current_path

    def note_paths_being_deleted(self, paths) -> None:
        self.note_paths_deleted(paths)

    def _clear_viewer_state(self) -> None:
        """Сбросить просмотрщик в пустое состояние (удалён последний файл)."""
        self._stop_player()
        self._pos = -1
        self._current_path = None
        self._pending_reset_pos = None
        self._deleted_index = None
        self._deleted_path = None
        self._proxy_generation += 1
        self._proxy_path = None
        self._proxy_scale = 1.0
        self.video_controls.hide()
        self.strip.clear()
        self._strip_positions = []
        self.view.clear()
        self.name_label.setText("—")
        self.meta_label.setText("")
        self.path_label.setText("")
        self.location_label.setText("—")
        self.tags_label.setText("—")
        self.exif_hint.setText(t('ui_f33626570359', "EXIF-данные недоступны"))
        self._show_rating(0)
        self._update_nav_buttons()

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
        self.crop_lock_btn.setText(t("crop_locked", "🔒 Зафиксировано") if locked else t("crop_free", "🔓 Свободно"))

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
        self.tags_label.setText(", ".join(tags) if tags else t("photo_no_tags", "нет тегов"))

    def _open_tags_dialog_current(self):
        catalog = getattr(self.model, "catalog", None)
        path = self._current_path
        if catalog is None or not path:
            return
        dlg = TagsDialog(catalog, [path], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._refresh_tags_current()
            self.model.refresh_metadata([path])
            self.tagsChanged.emit(path)

    def _load_exif_info(self, path: str):
        """Показать EXIF, GPS-координаты и метаданные файла."""
        self.location_label.setText(t("photo_folder_fmt", "Папка: {}").format(os.path.dirname(path)))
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
        self.exif_hint.setText(
            "\n".join(parts) if parts else t("exif_empty", "EXIF-данные есть, но пустые")
        )

        try:
            gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
            lat = self._gps_value(gps.get(2), gps.get(1))
            lon = self._gps_value(gps.get(4), gps.get(3))
            if lat is not None and lon is not None:
                self.location_label.setText(
                    t("photo_folder_gps_fmt", "Папка: {folder}\nGPS: {lat:.5f}, {lon:.5f}").format(
                        folder=os.path.dirname(path), lat=lat, lon=lon
                    )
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
        self.rating_label.setText(t("rating_of_10", "{stars} из 10").format(stars=stars) if stars else t("prop_no_rating", "без оценки"))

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
        # Модель может содержать заголовки секций, поэтому row != _pos;
        # обновляем словарь фото и шлём dataChanged на правильную строку.
        if not self.model.refresh_metadata([self._current_path]):
            photos = self.model.photoList()
            if 0 <= self._pos < len(photos) and isinstance(photos[self._pos], dict):
                photos[self._pos]["rating"] = int(stars)
            row = self._row_from_pos(self._pos)
            if row >= 0:
                idx = self.model.index(row, 0)
                self.model.dataChanged.emit(
                    idx, idx, [PhotoListModel.RatingRole]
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
        logger.warning("export failed: %s", msg)
        QMessageBox.warning(self, t('export_failed_title', "Экспорт правок"), str(msg))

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

    def retarget_path(self, old: str, new: str) -> None:
        """Переименованный файл остаётся текущим в просмотрщике.

        Нужно вызывать до перезагрузки модели: иначе старый ``_current_path``
        не найдётся после reset и просмотрщик переключится на соседнее фото.
        """
        if not old or not new:
            return
        for mapping in (
            self._rotations,
            self._rot_bases,
            self._rot_fines,
            self._flips,
            self._crops,
        ):
            if old in mapping:
                mapping[new] = mapping.pop(old)
        stack = self._undo_stacks.pop(old, None)
        if stack is not None:
            self._undo_stacks[new] = stack
        if (
            self._current_path
            and os.path.normpath(self._current_path) == os.path.normpath(old)
        ):
            self._current_path = new

    def _on_model_reset(self):
        path = self._current_path
        old_pos = self._pos
        deleted_index = None
        if (
            self._deleted_index is not None
            and self._deleted_path
            and path
            and os.path.normpath(self._deleted_path) == os.path.normpath(path)
        ):
            deleted_index = self._deleted_index
        self._deleted_index = None
        self._deleted_path = None
        self.strip.clear()
        self._strip_positions = []
        self._pos = -1
        self._pending_reset_pos = None
        if path is None:
            return
        # Старый кадр/звук не должен продолжать играть, пока грузится
        # следующая страница или выбирается соседний файл.
        self._stop_player()
        pos = self.model.indexOfPath(path)
        if pos >= 0 and self._ensure_loaded(pos):
            self._load(pos)
            self._sync_strip()
            return
        photos = self.model.photoList()
        count = len(photos)
        total = self.model.totalCount()
        if total <= 0:
            total = count
        if total <= 0:
            self._clear_viewer_state()
            self.backRequested.emit()
            return
        # Текущее фото исчезло (например, удалено из просмотрщика): остаёмся
        # в том же режиме и выбираем элемент, вставший на место удалённого
        # (min(deletedIndex, Count-1)); в конце списка — предыдущий. Старый
        # обработчик не должен принудительно ставить индекс 0.
        base_pos = deleted_index if deleted_index is not None else old_pos
        fallback = max(0, min(base_pos if base_pos >= 0 else 0, total - 1))
        if fallback >= count and self.model.canFetchMore():
            # Большая папка: после reset загружена только первая страница.
            # Догружаем до нужной позиции и выберем фото после rowsInserted.
            self._pending_reset_pos = fallback
            self.model.fetchMore()
            return
        fallback = max(0, min(fallback, count - 1))
        if not self._ensure_loaded(fallback):
            self._clear_viewer_state()
            self.backRequested.emit()
            return
        self._load(fallback)
        self._sync_strip()

    def _on_rows_inserted(self, _parent, _first, _last):
        target = self._pending_reset_pos
        if target is None:
            return
        if target < self.model.photoCount():
            self._pending_reset_pos = None
            if self._ensure_loaded(target):
                self._load(
                    target,
                    from_auto=bool(getattr(self, "_pending_shuffle_load", False)),
                )
                self._pending_shuffle_load = False
                self._sync_strip()
            return
        if self.model.canFetchMore():
            self.model.fetchMore()
            return
        self._pending_reset_pos = None
        count = self.model.photoCount()
        if count <= 0:
            self._clear_viewer_state()
            self.backRequested.emit()
            return
        fallback = min(target, count - 1)
        if self._ensure_loaded(fallback):
            self._load(fallback)
            self._sync_strip()
        else:
            self._clear_viewer_state()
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