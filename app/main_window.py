import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import (
    Q_ARG,
    QByteArray,
    QCoreApplication,
    QItemSelectionModel,
    QMetaObject,
    QModelIndex,
    QProcess,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QActionGroup, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import LineEdit, PushButton, SegmentedToggleToolItem, SegmentedToggleToolWidget
from qfluentwidgets import Theme as FluentTheme
from qfluentwidgets import setTheme as setFluentTheme
from qfluentwidgets import setThemeColor as setFluentThemeColor

from app import feed as feed_mod
from app import imaging, scan_settings, theme
from app.app_state import AppState
from app.backup_service import BackupService
from app.catalog import Catalog
from app.config import as_int, settings
from app.fsutil import move_to_recycle_bin, remove_empty_parents
from app.hashservice import HashService
from app.library_controller import LibraryController
from app.models import ROW_PHOTO, PhotoListModel
from app.paths import _is_under
from app.qt_limits import clamp_int32
from app.scan_controller import ScanController
from app.search_controller import SearchController
from app.thumbnail_cache import MAX_BUDGET_MB, MIN_BUDGET_MB
from app.ui.context_menus import ContextMenuFactory, _safe_exec, ensure_selection_on_right_click
from app.views.file_types import ALL_FILE_EXTS, FILE_TYPE_GROUPS
from app.views.folder_tree import FolderTree, list_icon, tag_icon, tree_icon
from app.views.photo_grid import PhotoGridView
from app.views.photo_page import PhotoPage
from app.views.tags import TagManagerDialog, TagPanel, TagsDialog
from app.workers import Worker, thumb_dest_for

logger = logging.getLogger(__name__)

# сохраняем оригинальный exec для совместимости с monkeypatch в тестах
_ORIGINAL_QMENU_EXEC = QMenu.exec

AUTO_SCAN_DELAY_MS = 15000  # первый фоновый скан — когда окно устоялось
SEARCH_MAX_RESULTS = 5000  # сколько совпадений поиска отдаём в ленту за раз
AUTO_SCAN_INTERVAL_MS = 10 * 60 * 1000  # период фонового обновления базы


class _MenuJobThread(QThread):
    """Фоновая работа для пунктов меню, не имеющих своего прогресс-диалога."""

    jobDone = Signal(str, object)   # job_id, результат
    jobFailed = Signal(str)

    def __init__(self, job_id: str, fn, args: tuple, parent=None):
        super().__init__(parent)
        self.job_id = job_id
        self._fn = fn
        self._args = args

    def run(self):
        try:
            result = self._fn(*self._args)
        except Exception as exc:
            logger.warning("menu job %s failed", self.job_id, exc_info=True)
            self.jobFailed.emit(str(exc))
        else:
            self.jobDone.emit(self.job_id, result)


class CleanupReportDialog(QDialog):
    """Итог «Удаление пустых директорий»: что удалено, что не удалось."""

    def __init__(self, removed: list[str], failed: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle("Удаление пустых директорий")
        self.resize(560, 440)
        self._removed = list(removed)
        self._failed = list(failed)
        layout = QVBoxLayout(self)
        parts = []
        if self._removed:
            parts.append(f"Удалено пустых папок: {len(self._removed)}")
        else:
            parts.append("Пустых папок не найдено")
        if self._failed:
            parts.append(f"Не удалось удалить: {len(self._failed)}")
        self._summary_lbl = QLabel("  ".join(parts))
        layout.addWidget(self._summary_lbl)
        list_w = QListWidget()
        for p in self._removed:
            list_w.addItem(QListWidgetItem(p))
        for p in self._failed:
            list_w.addItem(QListWidgetItem(f"⚠ {p}"))
        layout.addWidget(list_w, 1)
        close_btn = PushButton("Закрыть")
        close_btn.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_btn)
        layout.addLayout(row)


class _Spinner(QWidget):
    """Маленький анимированный индикатор выполнения (вращающаяся дуга)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self._angle = 0
        self._color = theme.current()["accent"]
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(60)

    def set_color(self, color: str):
        self._color = color
        self.update()

    def _tick(self):
        self._angle = (self._angle + 30) % 360
        self.update()

    def paintEvent(self, event):
        from PySide6.QtGui import QColor, QPainter, QPen

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(self._color), 2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(2, 2, 12, 12, self._angle * 16, 120 * 16)
        p.end()

    def start(self):
        if not self._timer.isActive():
            self._timer.start(60)

    def stop(self):
        self._timer.stop()


class _ElidedLabel(QLabel):
    """QLabel с многоточием: полный текст хранится отдельно и показывается в подсказке."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full_text = ""
        self.setWordWrap(False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, text: str):  # noqa: N802 (Qt API)
        self._full_text = text or ""
        self.setToolTip(self._full_text)
        self._apply_elide()

    def text(self) -> str:  # noqa: N802 (Qt API)
        return self._full_text

    def fullText(self) -> str:
        return self._full_text

    def _apply_elide(self):
        fm = self.fontMetrics()
        width = max(0, self.contentsRect().width())
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, width)
        if QLabel.text(self) != elided:
            QLabel.setText(self, elided)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._apply_elide()


class _TaskRow(QWidget):
    """Одна задача в очереди: шапка, подробности, полоса прогресса и процент."""

    cancelRequested = Signal(str)
    pauseRequested = Signal(str)  # emitted when pause/resume button clicked

    H_COMPACT = 56
    H_WITH_SUBTITLE = 64

    def __init__(self, key: str, title: str, parent=None, cancellable: bool = True, pausable: bool = False):
        super().__init__(parent)
        self.key = key
        self.cancellable = cancellable
        self.pausable = pausable
        self._paused = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 3)
        layout.setSpacing(3)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self.spinner = _Spinner(self)
        self.spinner.setFixedSize(16, 16)
        top.addWidget(self.spinner, 0, Qt.AlignmentFlag.AlignVCenter)
        self.title = _ElidedLabel(title, self)
        top.addWidget(self.title, 1, Qt.AlignmentFlag.AlignVCenter)
        
        # Pause/Resume button (only for pausable tasks)
        self.pause_btn = QToolButton()
        self.pause_btn.setText("⏸")
        self.pause_btn.setToolTip("Приостановить задачу")
        self.pause_btn.setMinimumSize(26, 26)
        self.pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        self.pause_btn.setVisible(pausable)
        top.addWidget(self.pause_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        
        self.cancel = QToolButton()
        self.cancel.setText("✕")
        self.cancel.setToolTip("Отменить задачу")
        self.cancel.setMinimumSize(26, 26)
        self.cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel.clicked.connect(lambda: self.cancelRequested.emit(self.key))
        self.cancel.setVisible(cancellable)
        top.addWidget(self.cancel, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(top)

        self.subtitle = _ElidedLabel("", self)
        self.subtitle.setVisible(False)
        layout.addWidget(self.subtitle)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(6)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        bottom.addWidget(self.bar, 1, Qt.AlignmentFlag.AlignVCenter)
        self.percent = QLabel("0%")
        self.percent.setMinimumWidth(38)
        self.percent.setFixedWidth(42)
        self.percent.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        bottom.addWidget(self.percent, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(bottom)

        self.apply_theme()
        self.setFixedHeight(self.H_COMPACT)

    def _on_pause_clicked(self):
        self._paused = not self._paused
        self.pause_btn.setText("▶" if self._paused else "⏸")
        self.pause_btn.setToolTip("Возобновить задачу" if self._paused else "Приостановить задачу")
        self.pauseRequested.emit(self.key)

    def apply_theme(self):
        """Перекрасить строку под текущую палитру (вызывается при смене темы)."""
        pal = theme.current()
        self.cancel.setStyleSheet(
            "QToolButton { border: none; background: transparent; border-radius: 4px; }"
            f"QToolButton:hover {{ background: {pal['menu_hover']}; }}"
        )
        self.pause_btn.setStyleSheet(
            "QToolButton { border: none; background: transparent; border-radius: 4px; }"
            f"QToolButton:hover {{ background: {pal['menu_hover']}; }}"
        )
        self.subtitle.setStyleSheet(f"color: {pal['muted']}; font-size: 11px;")
        self.percent.setStyleSheet(f"color: {pal['muted']}; font-size: 11px;")
        self.spinner.set_color(pal["accent"])

    def set_status(self, state: str):
        if state in ("completed", "cancelled", "failed"):
            self.spinner.stop()
            self.spinner.setVisible(False)
            self.cancel.setVisible(False)
            self.pause_btn.setVisible(False)
        elif state == "paused":
            self.spinner.stop()
            self.spinner.setVisible(True)
            self.cancel.setVisible(self.cancellable)
            self.pause_btn.setVisible(self.pausable)
            self._paused = True
            self.pause_btn.setText("▶")
            self.pause_btn.setToolTip("Возобновить задачу")
        else:
            self.spinner.setVisible(True)
            self.spinner.start()
            self.cancel.setVisible(self.cancellable)
            self.pause_btn.setVisible(self.pausable)
            self._paused = False
            self.pause_btn.setText("⏸")
            self.pause_btn.setToolTip("Приостановить задачу")

    def set_progress(self, done: int, total: int):
        # Qt-диапазоны — 32-битные: огромные значения (например, счётчики
        # в байтах) приводят к OverflowError в shiboken.
        done, total = clamp_int32(done), clamp_int32(total)
        if total and total > 0:
            self.percent.setVisible(True)
            self.bar.setRange(0, total)
            self.bar.setValue(max(0, min(done, total)))
            self.percent.setText(f"{int(done / total * 100)}%")
        else:
            # неопределённый прогресс: процент не показываем, полоса на всю ширину
            self.percent.setVisible(False)
            self.bar.setRange(0, 0)
            self.percent.setText("")

    def set_text(self, title: str, subtitle: str = ""):
        self.title.setText(title)
        self.subtitle.setText(subtitle)
        has_subtitle = bool(subtitle.strip())
        self.subtitle.setVisible(has_subtitle)
        self.setFixedHeight(self.H_WITH_SUBTITLE if has_subtitle else self.H_COMPACT)

    def is_paused(self) -> bool:
        return self._paused


from enum import IntEnum


class TaskPriority(IntEnum):
    """Task priority levels. Higher value = higher priority."""
    LOW = 0      # User-initiated: duplicates search, semantic analysis
    NORMAL = 1   # Normal background tasks
    HIGH = 2     # System-critical: scanning, hashing, database operations


class _TaskQueuePanel(QFrame):
    """Плавающая панель очереди задач в правом нижнем углу (стиль digiKam)."""

    taskCancelled = Signal(str)
    taskPauseRequested = Signal(str)  # emitted when user clicks pause/resume
    closed = Signal()  # emitted when user clicks close button

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tasks: dict[str, _TaskRow] = {}
        self._task_priorities: dict[str, TaskPriority] = {}
        self._task_pausable: dict[str, bool] = {}
        self._expanded = True
        self._auto_hide = True  # auto-hide when no active tasks
        self._viewer_active = False  # photo/video viewer hides the panel
        self._pause_lock = threading.Lock()
        self._currently_running_high_priority = False
        self.setObjectName("taskQueuePanel")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        # Адаптивная ширина: 30–40% от родителя, минимум 420, максимум 700.
        self.setMinimumWidth(420)
        self.setMaximumWidth(900)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(10, 8, 10, 8)
        self._root.setSpacing(6)

        self._header = QHBoxLayout()
        self._header.setContentsMargins(0, 0, 0, 0)
        self._header.setSpacing(8)
        title = QLabel("Очередь задач")
        title.setStyleSheet("font-weight: 600;")
        self._header.addWidget(title, 0, Qt.AlignmentFlag.AlignVCenter)
        self._count = QLabel("")
        self._header.addWidget(self._count, 0, Qt.AlignmentFlag.AlignVCenter)
        self._header.addStretch(1)
        self._toggle = QToolButton()
        self._toggle.setText("▾")
        self._toggle.setToolTip("Свернуть очередь задач")
        self._toggle.setMinimumSize(26, 26)
        self._toggle.clicked.connect(self._on_toggle)
        self._header.addWidget(self._toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        # Close button
        self._close_btn = QToolButton()
        self._close_btn.setText("✕")
        self._close_btn.setToolTip("Закрыть очередь задач")
        self._close_btn.setMinimumSize(26, 26)
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self._on_close)
        self._header.addWidget(self._close_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self._root.addLayout(self._header)

        self._container = QWidget()
        self._container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._root.addWidget(self._container)

        self.apply_theme()
        self.hide()

    def apply_theme(self):
        """Панель и строки читают цвета из текущей палитры, а не из констант."""
        pal = theme.current()
        self.setStyleSheet(
            "QFrame#taskQueuePanel { "
            f"background: {pal['card_bg']}; border: 1px solid {pal['card_border']}; "
            "border-radius: 8px; }"
        )
        self._count.setStyleSheet(f"color: {pal['muted']}; font-size: 11px;")
        for row in self._tasks.values():
            row.apply_theme()

    # ---------------------------------------------------------------- геометрия
    def _fit(self):
        """Высота строго по содержимому; никаких фиксированных пустот."""
        margins = self._root.contentsMargins()
        header_h = max(24, self._header.sizeHint().height())
        body_h = 0
        if self._expanded and self._tasks:
            rows = list(self._tasks.values())
            body_h = sum(r.height() for r in rows) + self._layout.spacing() * (len(rows) - 1)
        height = margins.top() + margins.bottom() + header_h
        if body_h:
            height += self._root.spacing() + body_h
        self.setFixedHeight(height)
        self._notify_position()

    def _notify_position(self):
        parent = self.parent()
        callback = getattr(parent, "_position_task_queue", None)
        if callable(callback):
            callback()

    def isExpanded(self) -> bool:
        return self._expanded

    def collapsedWidth(self) -> int:
        """Natural width of the collapsed header: label, count and two buttons."""
        widths = [
            self._count.sizeHint().width(),
            self._toggle.sizeHint().width(),
            self._close_btn.sizeHint().width(),
        ]
        margins = self._root.contentsMargins()
        spacing = self._header.spacing() * 2
        return int(sum(widths) + margins.left() + margins.right() + spacing + 8)

    def _on_toggle(self):
        self._expanded = not self._expanded
        self._toggle.setText("▾" if self._expanded else "▸")
        self._toggle.setToolTip(
            "Свернуть очередь задач" if self._expanded else "Развернуть очередь задач"
        )
        self._container.setVisible(self._expanded)
        self._fit()

    def _on_close(self):
        """Handle close button click - hide panel and emit closed signal."""
        self.hide()
        self.closed.emit()

    def set_auto_hide(self, enabled: bool):
        """Enable/disable auto-hide when queue becomes empty."""
        self._auto_hide = enabled

    # ------------------------------------------------------------------- задачи
    def add_task(self, key: str, title: str, subtitle: str = "", cancellable: bool = True, 
                 priority: TaskPriority = TaskPriority.NORMAL, pausable: bool = False):
        """Add or update a task with priority support."""
        row = self._tasks.get(key)
        if row is not None:
            row.cancellable = cancellable
            row.cancel.setVisible(cancellable)
            old_h = row.height()
            row.set_text(title, subtitle)
            if row.height() != old_h:
                self._fit()
            return
        
        row = _TaskRow(key, title, self, cancellable=cancellable, pausable=pausable)
        row.set_text(title, subtitle)
        row.cancelRequested.connect(self._on_cancel)
        row.pauseRequested.connect(self._on_pause_requested)
        self._layout.addWidget(row)
        self._tasks[key] = row
        self._task_priorities[key] = priority
        self._task_pausable[key] = pausable
        
        # Set initial status to running
        row.set_status("running")
        
        # Check if we should pause this task due to high-priority task running
        if priority < TaskPriority.HIGH and self._currently_running_high_priority:
            row.set_status("paused")
        
        # The floating panel would overlap video controls in the viewer.
        if not self._viewer_active:
            self.show()
        self._update_count()
        self._fit()
        self._reorder_tasks()

    def _reorder_tasks(self):
        """Reorder tasks in layout based on priority (high priority first)."""
        # Sort tasks by priority (high first) then by insertion order
        sorted_keys = sorted(
            self._tasks.keys(),
            key=lambda k: (-self._task_priorities.get(k, TaskPriority.NORMAL), list(self._tasks.keys()).index(k))
        )
        
        # Re-add widgets in priority order
        for i, key in enumerate(sorted_keys):
            row = self._tasks[key]
            if self._layout.indexOf(row) != i:
                self._layout.removeWidget(row)
                self._layout.insertWidget(i, row)

    def update_task(self, key: str, done: int = 0, total: int = 0, subtitle: str = ""):
        row = self._tasks.get(key)
        if row is None:
            # задача уже снята (отмена/завершение): запоздавший прогресс не
            # должен воскрешать строку в очереди
            return
        if subtitle:
            old_h = row.height()
            row.set_text(row.title.text(), subtitle)
            if row.height() != old_h:
                self._fit()
        row.set_progress(done, total)
        self._update_count()
        self._fit()

    def remove_task(self, key: str):
        """Remove a task and clean up. Auto-resume paused tasks if needed."""
        was_high_priority = self._task_priorities.get(key, TaskPriority.NORMAL) >= TaskPriority.HIGH
        
        row = self._tasks.pop(key, None)
        if row is None:
            return
        self._layout.removeWidget(row)
        row.hide()
        row.deleteLater()
        self._task_priorities.pop(key, None)
        self._task_pausable.pop(key, None)
        
        self._update_count()
        
        # If a high-priority task was removed, check if we can resume paused tasks
        if was_high_priority:
            self._currently_running_high_priority = any(
                self._task_priorities.get(k, TaskPriority.NORMAL) >= TaskPriority.HIGH
                for k in self._tasks
            )
            if not self._currently_running_high_priority:
                self._resume_paused_tasks()
        
        # Auto-hide when no tasks left
        if not self._tasks and self._auto_hide:
            self.hide()
        self._fit()

    def _resume_paused_tasks(self):
        """Resume all paused tasks that were waiting for high-priority tasks."""
        with self._pause_lock:
            for key, row in self._tasks.items():
                if row.is_paused() and self._task_pausable.get(key, False):
                    row.set_status("running")
                    self.taskPauseRequested.emit(key)

    def set_status(self, key: str, state: str):
        row = self._tasks.get(key)
        if row is not None:
            row.set_status(state)
            # Track high-priority running state
            priority = self._task_priorities.get(key, TaskPriority.NORMAL)
            if priority >= TaskPriority.HIGH:
                if state == "running":
                    self._currently_running_high_priority = True
                    self._pause_lower_priority_tasks()
                elif state in ("completed", "cancelled", "failed", "paused"):
                    self._currently_running_high_priority = any(
                        self._task_priorities.get(k, TaskPriority.NORMAL) >= TaskPriority.HIGH
                        and self._tasks[k].is_paused() is False
                        for k in self._tasks
                    )
                    if not self._currently_running_high_priority:
                        self._resume_paused_tasks()

    def _pause_lower_priority_tasks(self):
        """Pause all lower-priority tasks when a high-priority task starts."""
        with self._pause_lock:
            for key, row in self._tasks.items():
                priority = self._task_priorities.get(key, TaskPriority.NORMAL)
                if priority < TaskPriority.HIGH and self._task_pausable.get(key, False) and not row.is_paused():
                    row.set_status("paused")
                    self.taskPauseRequested.emit(key)

    def _on_pause_requested(self, key: str):
        """Handle user clicking pause/resume on a task."""
        row = self._tasks.get(key)
        if row and self._task_pausable.get(key, False):
            # User can only resume if no high-priority task is running
            if row.is_paused() and self._currently_running_high_priority:
                # Show tooltip or status that resume is blocked
                row.set_text(row.title.text(), "Ожидание завершения приоритетной задачи...")
                QTimer.singleShot(3000, lambda: row.set_text(row.title.text(), ""))
                return
            self.taskPauseRequested.emit(key)

    def _on_cancel(self, key: str):
        self.taskCancelled.emit(key)

    def _update_count(self):
        n = len(self._tasks)
        self._count.setText(f"({n})" if n else "")


class MainWindow(QMainWindow):
    orphanThumbsRemoved = Signal(int)  # фоновая уборка кэша миниатюр: сколько удалено

    def __init__(self, data_dir: Path):
        super().__init__()
        self.orphanThumbsRemoved.connect(self._on_orphan_thumbs_removed)
        self.setWindowTitle("PhotoDesk")
        self.resize(1280, 800)
        self.setMinimumSize(900, 600)
        # восстановление геометрии окна (self.settings ещё не создан —
        # обращение к несуществующему атрибуту здесь глоталось исключением)
        try:
            geo = settings().value("ui/geometry")
            if geo:
                self.restoreGeometry(geo)
        except Exception:
            logger.debug("restore geometry failed", exc_info=True)

        self.data_dir = data_dir
        self.settings = settings()
        try:
            from app.imaging import ALL_SUPPORTED_EXTS, DOCUMENT_EXTS, VIDEO_EXTS
            raw = self.settings.value("file_types/enabled", "")
            if raw:
                exts = [x.strip().lower() for x in str(raw).split(",") if x.strip()]
                # миграция: старые настройки не содержали видео/документы — добавить их
                # (только один раз, чтобы не затирать пользовательский выбор)
                migrated = str(self.settings.value("file_types/migrated_v2", "false")).lower() == "true"
                if not migrated:
                    if not (set(exts) & set(VIDEO_EXTS)):
                        exts = exts + sorted(VIDEO_EXTS)
                    if not (set(exts) & set(DOCUMENT_EXTS)):
                        exts = exts + sorted(DOCUMENT_EXTS)
                    self.settings.setValue("file_types/migrated_v2", "true")
                self.settings.setValue("file_types/enabled", ",".join(sorted(set(exts))))
                self.settings.sync()
                imaging.set_allowed_exts(exts)
            else:
                self.settings.setValue("file_types/enabled", ",".join(sorted(ALL_SUPPORTED_EXTS)))
                self.settings.sync()
                imaging.set_allowed_exts(list(ALL_SUPPORTED_EXTS))
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        # Библиотека остаётся в catalog.db, а тяжёлый кеш (хеши, семантика,
        # результаты поиска дубликатов) — в отдельном similarity.db рядом
        # с кэшем ORB-признаков.
        self.catalog = Catalog(
            data_dir / "catalog.db",
            similarity_path=data_dir / "similarity" / "similarity.db",
        )
        # старый кэш признаков лежал в корне данных — переносим один раз
        from app.features import relocate_feature_cache

        relocate_feature_cache(
            str(data_dir / "features"), self.catalog.features_dir
        )
        # сироты базы (папки вне корней, например Downloads из старой базы)
        # вычищаются разово при запуске — дерево их и так не показывает
        self.catalog.prune_outside_roots()
        self.thumbs_dir = str(data_dir / "thumbs")

        # Сервис бэкапа БД (T4.1)
        self._backup_service = BackupService(
            self.catalog,
            self,
            keep=as_int(self.settings.value("backups/keep_count", 10), 10),
        )
        self._backup_service.backupDone.connect(
            lambda p: self.statusBar().showMessage(f"Бэкап создан: {p}", 8000)
        )
        self._backup_service.backupFailed.connect(
            lambda m: self.statusBar().showMessage(f"Ошибка бэкапа: {m}", 8000)
        )
        self._backup_service.start()

        # периодическая проверка давления памяти (T1.8)
        self._mem_timer = QTimer(self)
        self._mem_timer.setInterval(30_000)
        self._mem_timer.timeout.connect(self._check_memory_pressure)
        self._mem_timer.start()

        # Фоновая проверка целостности БД при старте (не блокирует UI)
        def _integrity_bg():
            try:
                res = self.catalog.integrity_check()
                if res and res.lower() not in ("ok",):
                    logger.warning("DB integrity check: %s", res)
                    try:
                        QMetaObject.invokeMethod(
                            self, "_show_integrity_warning",
                            Qt.ConnectionType.QueuedConnection,
                            Q_ARG(str, res),
                        )
                    except Exception:
                        pass
            except Exception:
                logger.debug("integrity check failed", exc_info=True)

        import threading
        threading.Thread(target=_integrity_bg, daemon=True).start()

        self._thread = QThread(self)
        self._worker = Worker(
            self.thumbs_dir,
            str(data_dir / "catalog.db"),
            self.catalog.similarity_path,
        )
        self._worker.moveToThread(self._thread)
        self._worker.folderScanned.connect(self._on_folder_scanned)
        self._worker.foldersScanned.connect(self._on_root_folders_scanned)
        self._worker.photosScanned.connect(self._on_photos_scanned)
        self._worker.thumbReady.connect(self._on_thumb_ready)
        self._worker.thumbFailed.connect(self._on_thumb_failed)
        self._worker.scanCancelled.connect(self._on_scan_cancelled)
        self._worker.thumbCancelled.connect(self._on_thumb_cancelled)
        self._worker.progress.connect(self._on_worker_progress)
        self._thread.start(QThread.Priority.LowPriority)
        thread = self._thread
        self.destroyed.connect(
            lambda _obj=None, _thread=thread: (
                _thread.quit() if _thread.isRunning() else None,
                _thread.wait(2000),
            )
        )

        self.setStyleSheet(theme.build_qss())
        self._build_menu()
        self._build_ui()
        self._restore_state()
        saved_theme = self.settings.value("theme", "dark")
        if saved_theme in ("dark", "light"):
            self._set_theme(saved_theme)
        QTimer.singleShot(100, self._startup_load)
        QTimer.singleShot(20_000, self._cleanup_orphan_thumbs_background)
        QTimer.singleShot(90_000, self._cleanup_features_background)
        if self.catalog.vacuum_pending:
            QTimer.singleShot(45_000, self._vacuum_after_migration)

    def _show_integrity_warning(self, result: str):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(
            self, "Проверка базы данных",
            f"Обнаружена проблема целостности БД: {result}\n\n"
            "Рекомендуется восстановить из бэкапа (Сервис → Инструменты).",
            QMessageBox.StandardButton.Ok,
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_task_queue()

    def showEvent(self, event):
        super().showEvent(event)
        self._position_task_queue()

    def _position_task_queue(self):
        if not hasattr(self, "_task_queue"):
            return
        panel = self._task_queue
        margin = 12
        if panel.isExpanded():
            # 30–40% ширины окна, ограниченные min/max виджета
            panel_width = max(panel.minimumWidth(), min(panel.maximumWidth(), int(self.width() * 0.38)))
        else:
            # collapsed: only the header ("Очередь задач" + two buttons)
            panel_width = panel.collapsedWidth()
        panel.setFixedWidth(panel_width)
        x = max(margin, self.width() - panel.width() - margin)
        # above status bar
        status_h = self.statusBar().height() if self.statusBar() else 0
        y = max(margin, self.height() - panel.height() - status_h - margin)
        panel.move(x, y)
        panel.raise_()

    def closeEvent(self, event):
        self._closing = True
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.saveState())
        self.settings.setValue("current_folder", self._current_folder or "")
        # sync после всех setValue: иначе splitter/current_folder могли не
        # дойти до диска (sync стоял раньше них) и терялись при перезапуске
        self.settings.sync()
        # tree_mode сохраняет _set_tree_mode: из self.tree.mode нельзя —
        # в режиме «теги» дерево остаётся в прежнем режиме и затёрло бы выбор
        self._scan_ctrl.stop()
        self._backup_service.stop()
        self._backup_service.wait(10.0)
        # отменяем и дожидаемся фоновых загрузок библиотеки и экспорта,
        # иначе QThread уничтожается работающим и процесс падает на выходе
        self._lib_ctrl.stop()
        self._search_ctrl.stop()
        self.model.stop_fetching()
        try:
            self.photo_page.shutdown(5.0)
        except Exception:
            logger.debug("photo page shutdown failed", exc_info=True)
        # 8 с > PRAGMA busy_timeout=5000: поток, ожидавший SQLite-лок,
        # успеет выйти до уничтожения QWidget/интерпретатора
        if not self._lib_ctrl.loader.wait(8000):
            logger.error("загрузки библиотеки не завершились при закрытии")
        if not self._search_ctrl.loader.wait(8000):
            logger.error("загрузки поиска не завершились при закрытии")
        if not self._hash_svc.stop_and_wait(10.0):
            logger.error("hash thread still running at close — data may be written after exit")
        self._stop_worker()
        # QThread операции (скан/оптимизация/сброс кэша) не имеет родителя:
        # без ожидания он уничтожится работающим и уронит процесс
        self._wait_background_thread(
            getattr(self, "_op_thread", None), 10.0, "operation"
        )
        if self._dup_page is not None:
            self._dup_page.shutdown()
            QCoreApplication.processEvents()
        # фоновые демоны (уборка сирот, чистка кэша признаков, VACUUM после
        # миграции) — дожидаемся их завершения, чтобы не ронять процесс и не
        # убивать VACUUM в середине записи; по таймауту оставляем демонами
        for thread in list(self._menu_jobs):
            if thread.isRunning():
                thread.wait(5000)
                if thread.isRunning():
                    logger.warning("menu job %s still running at close", thread.job_id)
        for t in list(self._maintenance_threads):
            if t is not None and t.is_alive():
                t.join(5.0)
                if t.is_alive():
                    logger.warning(
                        "фоновый поток %s не завершился за 5 с — оставляю демоном",
                        t.name,
                    )
        super().closeEvent(event)

    def _on_scan_cancelled(self, root: str):
        self._scanning_roots.discard(root)
        self._scan_modes.pop(root, None)
        self._scan_visited.pop(root, None)
        self._refresh_hash_pause_state()
        self._update_scan_indicator()
        # хеширование ждало окончания скана: если скан отменён, его нужно либо
        # запустить, либо убрать «вечную» строку ожидания из очереди
        if not self._scanning_roots:
            # строка скана снимается только здесь: при отмене foldersScanned
            # уже не придёт, и задача осталась бы «выполняющейся» навсегда
            self._task_queue.remove_task("scan")
            if self._hash_cancel_requested or not self._hash_enabled():
                self._task_queue.remove_task("hash")
            elif not self._hash_svc.running:
                self._maybe_start_hashing()
        self.statusBar().showMessage(f"Сканирование отменено: {root}", 5000)

    def _cancel_active_scans(self):
        """Попросить воркер прервать все идущие сканы (кнопка «Отмена»).

        Именно прямой вызов, а не ``invokeMethod``: пока ``_scan`` работает,
        цикл событий потока воркера занят, и отложенный слот выполнится только
        после завершения скана — то есть «Отмена» опоздала бы.
        """
        for root in list(self._scanning_roots):
            self._worker.request_cancel(root)

    def _on_task_cancelled(self, key: str):
        # Отмена в очереди должна дойти и до фонового потока операции:
        # иначе строка исчезнет, а поток продолжит сканировать/оптимизировать
        op_thread = getattr(self, "_op_thread", None)
        if op_thread is not None and op_thread.isRunning():
            expected = "scan" if op_thread.op == "scan" else f"op_{op_thread.op}"
            if key == expected:
                op_thread.cancel()
        if key == "scan":
            self._cancel_active_scans()
            # строку убирает _on_scan_cancelled, когда воркер реально прервался:
            # иначе запоздавший прогресс успел бы вернуть её обратно
        elif key == "hash":
            self._hash_cancel_requested = True
            self._hash_svc.stop()
            self._task_queue.remove_task("hash")
            # Hash service stopped - check if we can resume other tasks
            self._task_queue.set_status("hash", "cancelled")
        elif key == "duplicates":
            if self._dup_page is not None:
                self._dup_page._stop_search()
            self._task_queue.remove_task("duplicates")
            # Duplicates search cancelled - resume any paused high-priority tasks
            self._task_queue.set_status("duplicates", "cancelled")

    def _on_task_pause_requested(self, key: str):
        """Handle user clicking pause/resume on a task."""
        if key == "hash":
            if self._hash_svc.running:
                # Check if paused - if so, resume; if running, pause
                if self._hash_svc.paused:
                    self._hash_svc.update_pause_state(False)
                    self._task_queue.set_status("hash", "running")
                else:
                    self._hash_svc.update_pause_state(True)
                    self._task_queue.set_status("hash", "paused")
        elif key == "duplicates":
            ctrl = self._dup_page._new_ctrl if self._dup_page is not None else None
            if ctrl is not None and ctrl.searching:
                if ctrl.is_paused:
                    ctrl.resume()
                    self._task_queue.set_status("duplicates", "running")
                else:
                    ctrl.pause()
                    self._task_queue.set_status("duplicates", "paused")
        elif key == "scan":
            if self._worker is not None:
                if self._worker.is_paused:
                    self._worker.resume_scan()
                    self._task_queue.set_status("scan", "running")
                else:
                    self._worker.pause_scan()
                    self._task_queue.set_status("scan", "paused")

    def _on_task_queue_closed(self):
        """User clicked close button on task queue - disable auto-hide so it stays closed."""
        self._task_queue.set_auto_hide(False)

    def _stop_worker(self):
        worker = getattr(self, "_worker", None)
        if worker is not None:
            try:
                worker.shutdown()
            except Exception:
                logger.debug("worker shutdown failed", exc_info=True)
        thread = getattr(self, "_thread", None)
        if thread is not None and thread.isRunning():
            thread.quit()
            # quit() не прерывает уже выполняющийся слот: активный скан
            # завершается только по флагу отмены из worker.shutdown().
            # Ждём реального выхода — иначе QThread уничтожится работающим,
            # и Qt аварийно завершит процесс ("Destroyed while running").
            deadline = time.monotonic() + 15.0
            while thread.isRunning() and time.monotonic() < deadline:
                thread.wait(50)
                QCoreApplication.processEvents()
            if thread.isRunning():
                logger.error("worker thread did not stop in 15 s — terminating")
                thread.terminate()
                thread.wait(1000)

    def _wait_background_thread(self, thread, timeout: float, label: str):
        """Дождаться/остановить QThread, запущенный из меню (скан, оптимизация).

        Такие потоки не имеют родителя и держатся только ссылкой из окна —
        без ожидания они уничтожались работающими и валили приложение.
        """
        if thread is None or not thread.isRunning():
            return
        thread.quit()
        deadline = time.monotonic() + timeout
        while thread.isRunning() and time.monotonic() < deadline:
            thread.wait(50)
            QCoreApplication.processEvents()
        if thread.isRunning():
            logger.error("%s thread did not stop in %.0f s — terminating", label, timeout)
            thread.terminate()
            thread.wait(1000)

    def _build_menu(self):
        bar = self.menuBar()

        file_menu = bar.addMenu("Файл")
        open_act = QAction("Открыть папку…", self)
        open_act.triggered.connect(self._open_folder_dialog)
        file_menu.addAction(open_act)
        file_menu.addSeparator()
        del_act = QAction("Удалить выбранное", self)
        del_act.triggered.connect(self._delete_selected)
        file_menu.addAction(del_act)
        file_menu.addSeparator()
        exit_act = QAction("Выход", self)
        exit_act.triggered.connect(self.close)
        file_menu.addAction(exit_act)

        # «Вид» — подменю для файлов и папок: сортировка + порядок отображения
        self._view_menu = bar.addMenu("Вид")

        # вместо клавиши F11: полноэкранный режим доступен из меню
        fullscreen_act = QAction("Полноэкранный просмотр", self)
        fullscreen_act.triggered.connect(lambda: self.photo_page._toggle_fullscreen())
        self._view_menu.addAction(fullscreen_act)
        self._view_menu.addSeparator()

        files_menu = self._view_menu.addMenu("Файлы")
        self._sort_group = QActionGroup(self)
        self._sort_actions = {}
        for key, label in (("name", "По имени"), ("date", "По дате"), ("size", "По размеру")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "name")
            act.triggered.connect(lambda _=False, k=key: self._set_sort(k))
            self._sort_group.addAction(act)
            files_menu.addAction(act)
            self._sort_actions[key] = act

        files_menu.addSeparator()
        self._sort_dir_group = QActionGroup(self)
        self._sort_asc_act = QAction("По возрастанию", self, checkable=True)
        self._sort_desc_act = QAction("По убыванию", self, checkable=True)
        self._sort_asc_act.setChecked(True)
        self._sort_dir_group.addAction(self._sort_asc_act)
        self._sort_dir_group.addAction(self._sort_desc_act)
        self._sort_asc_act.triggered.connect(lambda: self._set_sort_dir(False))
        self._sort_desc_act.triggered.connect(lambda: self._set_sort_dir(True))
        files_menu.addAction(self._sort_asc_act)
        files_menu.addAction(self._sort_desc_act)

        # «Папки» — та же структура, что у «Файлов»: сортировка, разделитель,
        # порядок. Панель слева больше не содержит своих списков сортировки.
        folders_menu = self._view_menu.addMenu("Папки")
        self._folder_sort_group = QActionGroup(self)
        self._folder_sort_actions = {}
        for key, label in (
            ("name", "По имени"),
            ("date", "По дате"),
            ("size", "По размеру"),
            ("count", "По количеству"),
        ):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "name")
            act.triggered.connect(lambda _=False, k=key: self._set_folder_sort(k))
            self._folder_sort_group.addAction(act)
            folders_menu.addAction(act)
            self._folder_sort_actions[key] = act

        folders_menu.addSeparator()
        self._folder_dir_group = QActionGroup(self)
        self._folder_asc_act = QAction("По возрастанию", self, checkable=True)
        self._folder_desc_act = QAction("По убыванию", self, checkable=True)
        self._folder_asc_act.setChecked(True)
        self._folder_dir_group.addAction(self._folder_asc_act)
        self._folder_dir_group.addAction(self._folder_desc_act)
        self._folder_asc_act.triggered.connect(lambda: self._set_folder_sort_dir(False))
        self._folder_desc_act.triggered.connect(lambda: self._set_folder_sort_dir(True))
        folders_menu.addAction(self._folder_asc_act)
        folders_menu.addAction(self._folder_desc_act)

        # «Размер эскизов»
        size_menu = bar.addMenu("Размер эскизов")
        self._size_group = QActionGroup(self)
        self._size_actions = {}
        for key, label in (("small", "Маленькие"), ("medium", "Средние"), ("large", "Большие"), ("huge", "Огромные")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "medium")
            act.triggered.connect(lambda _=False, k=key: self._set_thumb_size(k))
            self._size_group.addAction(act)
            size_menu.addAction(act)
            self._size_actions[key] = act

        # «Тема»
        theme_menu = bar.addMenu("Тема")
        self._theme_group = QActionGroup(self)
        self._theme_actions = {}
        for key, label in (("light", "Светлая"), ("dark", "Тёмная")):
            act = QAction(label, self, checkable=True)
            act.setChecked(key == "dark")
            act.triggered.connect(lambda _=False, k=key: self._set_theme(k))
            self._theme_group.addAction(act)
            theme_menu.addAction(act)
            self._theme_actions[key] = act

        service_menu = bar.addMenu("Сервис")

        # --- Настройки ---
        settings_act = QAction("Настройки…", self)
        settings_act.setStatusTip("Общие настройки приложения")
        settings_act.triggered.connect(self._open_settings)
        service_menu.addAction(settings_act)

        # --- Инструменты ---
        tools_menu = service_menu.addMenu("Инструменты")
        self._dup_act = QAction("Поиск дубликатов", self)
        self._dup_act.setStatusTip(
            "Найти одинаковые и похожие фото по библиотеке или текущей папке"
        )
        self._dup_act.triggered.connect(self._open_duplicates)
        tools_menu.addAction(self._dup_act)

        cleanup_act = QAction("Удаление пустых директорий…", self)
        cleanup_act.setStatusTip(
            "Найти и удалить пустые папки внутри отслеживаемых корней"
        )
        cleanup_act.triggered.connect(self._cleanup_empty_dirs)
        tools_menu.addAction(cleanup_act)

        tools_menu.addSeparator()
        cache_act = QAction("Очистить кэш миниатюр…", self)
        cache_act.setStatusTip("Удалить старые миниатюры, если кэш превышает лимит")
        cache_act.triggered.connect(self._enforce_thumb_cache_limit)
        tools_menu.addAction(cache_act)

        tools_menu.addSeparator()
        compress_act = QAction("Сжать старые миниатюры (WebP)", self)
        compress_act.triggered.connect(self._compress_old_thumbs)
        tools_menu.addAction(compress_act)

        tools_menu.addSeparator()
        backup_act = QAction("Создать бэкап БД сейчас", self)
        backup_act.setStatusTip("Создать резервную копию catalog.db и similarity.db")
        backup_act.triggered.connect(self._backup_now)
        tools_menu.addAction(backup_act)

        restore_act = QAction("Восстановить из бэкапа…", self)
        restore_act.setStatusTip("Восстановить БД из файла бэкапа (требуется перезапуск)")
        restore_act.triggered.connect(self._restore_backup)
        tools_menu.addAction(restore_act)

        # --- Менеджер папок ---
        fm_act = QAction("Менеджер папок…", self)
        fm_act.setStatusTip("Режимы сканирования папок (как в Picasa Folder Manager)")
        fm_act.triggered.connect(self._open_folder_manager)
        service_menu.addAction(fm_act)

        # --- Менеджер тегов ---
        tags_act = QAction("Менеджер тегов…", self)
        tags_act.setStatusTip("Управление тегами (создание, переименование, удаление)")
        tags_act.triggered.connect(self._tags_or_tag_manager)
        service_menu.addAction(tags_act)
        self._tag_manager_act = tags_act

        help_menu = bar.addMenu("Справка")
        about_act = QAction("О программе", self)
        about_act.triggered.connect(self._show_about)
        help_menu.addAction(about_act)

    def _build_ui(self):
        self.splitter = QSplitter(Qt.Orientation.Horizontal)

        panel = QFrame()
        panel.setObjectName("panel")
        # fixed width делал разделитель мёртвым и обесценивал
        # splitter.saveState()/restoreState(): пользователь не мог изменить
        # ширину панели, а сохранённое состояние игнорировалось
        panel.setMinimumWidth(200)
        panel.setMaximumWidth(480)
        panel_l = QVBoxLayout(panel)
        panel_l.setContentsMargins(8, 8, 8, 8)
        panel_l.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(4)
        self._panel_title = QLabel("Папки")
        self._panel_title.setObjectName("panelHeader")
        header.addWidget(self._panel_title)
        header.addStretch(1)
        self.tree_mode_switch = SegmentedToggleToolWidget()
        list_item = SegmentedToggleToolItem()
        list_item.setIcon(list_icon())
        list_item.setToolTip("Список папок")
        tree_item = SegmentedToggleToolItem()
        tree_item.setIcon(tree_icon())
        tree_item.setToolTip("Древо папок")
        tag_item = SegmentedToggleToolItem()
        tag_item.setIcon(tag_icon())
        tag_item.setToolTip("Теги")
        self.tree_mode_switch.addWidget("list", list_item, lambda: self._set_tree_mode("list"))
        self.tree_mode_switch.addWidget("tree", tree_item, lambda: self._set_tree_mode("tree"))
        self.tree_mode_switch.addWidget("tag", tag_item, lambda: self._set_tree_mode("tag"))
        self.tree_mode_switch.setCurrentItem("tree")
        header.addWidget(self.tree_mode_switch)
        panel_l.addLayout(header)

        self.tree = FolderTree()
        self.tree.setObjectName("folderTree")
        self.tree.folderSelected.connect(self._on_folder_selected)
        self.tree.filesDropped.connect(self._on_files_dropped)
        self.tree.folderContextMenuRequested.connect(self._on_folder_context_menu)
        self.tag_panel = TagPanel(self.catalog)
        self.tag_panel.tagSelected.connect(self._on_tag_selected)
        self.tag_panel.tagsChanged.connect(self._on_tags_changed)
        # список папок / древо папок / теги — три вида одной панели
        self.panel_stack = QStackedWidget()
        self.panel_stack.addWidget(self.tree)
        self.panel_stack.addWidget(self.tag_panel)
        panel_l.addWidget(self.panel_stack, 1)

        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(0)

        toolbar = QWidget()
        toolbar.setObjectName("toolbar")
        toolbar_l = QHBoxLayout(toolbar)
        toolbar_l.setContentsMargins(12, 8, 12, 8)
        toolbar_l.setSpacing(10)
        # слайдер размера эскизов (как в Picasa: рядом с поиском, вверху)
        self.size_slider = QSlider(Qt.Orientation.Horizontal)
        self.size_slider.setRange(0, 3)
        self.size_slider.setValue(1)
        self.size_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self.size_slider.setFixedWidth(110)
        self.size_slider.setToolTip("Размер эскизов")
        toolbar_l.addWidget(self.size_slider)
        self.search = LineEdit()
        self.search.setAccessibleName("Поиск фото")
        self.search.setPlaceholderText("Поиск по имени файла или папке…")
        self.search.setClearButtonEnabled(True)
        # поиск — с паузой после ввода: на большой базе каждый символ запускал бы
        # запрос; очистка поля применяется сразу
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._flush_search)
        self.search.textChanged.connect(self._on_search_text_changed)
        toolbar_l.addWidget(self.search, 1)
        right_l.addWidget(toolbar)

        # полоса статистики над сеткой (референс Picasa: «Displaying…»)
        self.stats_bar = QWidget()
        self.stats_bar.setObjectName("statsBar")
        stats_l = QHBoxLayout(self.stats_bar)
        stats_l.setContentsMargins(12, 6, 12, 6)
        stats_l.setSpacing(12)
        self.stats_label = QLabel("")
        self.stats_label.setObjectName("statsLabel")
        stats_l.addWidget(self.stats_label, 1)
        self.stats_bar.hide()
        right_l.addWidget(self.stats_bar)
        # подключение после начального setValue, чтобы не сработать на старте
        self.size_slider.valueChanged.connect(self._on_size_slider)

        self.stack = QStackedWidget()
        self.empty = QWidget()
        self.empty.setObjectName("emptyPage")
        empty_l = QVBoxLayout(self.empty)
        hint = QLabel("Откройте папку (Файл → Открыть папку…)\nили перетащите её в окно")
        hint.setObjectName("emptyHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_l.addWidget(hint)
        self.grid = PhotoGridView()
        self.grid.setObjectName("photoGrid")
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.grid)
        right_l.addWidget(self.stack, 1)

        self.splitter.addWidget(panel)
        self.splitter.addWidget(right)
        self.splitter.setSizes([260, 900])  # сохраняем прежнюю стартовую ширину
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)

        self.pages = QStackedWidget()
        library_page = QWidget()
        library_l = QVBoxLayout(library_page)
        library_l.setContentsMargins(0, 0, 0, 0)
        library_l.addWidget(self.splitter, 1)
        self.pages.addWidget(library_page)

        self.setCentralWidget(self.pages)
        self.setStatusTip("Готово")

        self.model = PhotoListModel(self.thumbs_dir, budget_mb=self._thumb_ram_budget())
        self.model.catalog = self.catalog
        self.model.thumb_cache_limit = self._thumb_cache_limit()
        self.model._page_size = as_int(self.settings.value("view/prefetch_count", 2000), 2000)
        self.model.thumbRequested.connect(self._on_thumb_requested)
        self.model.modelAboutToBeReset.connect(self._on_model_about_to_reset)
        self.model.modelReset.connect(self._on_model_reset_restore)

        self._lib_ctrl = LibraryController(self.catalog, self.model, self)
        self._search_ctrl = SearchController(self.catalog, self.model, self)
        self.app_state = AppState(self)
        self._lib_ctrl.overviewReady.connect(self._apply_overview)
        self._lib_ctrl.folderReady.connect(self._apply_folder_view)
        self._lib_ctrl.tagReady.connect(self._apply_tag_view)
        self._lib_ctrl.titleChanged.connect(lambda t: self._panel_title.setText(t))
        self._search_ctrl.searchReady.connect(self._apply_search_results)
        self._search_ctrl.titleChanged.connect(lambda t: self._panel_title.setText(t))
        self.grid.setModel(self.model)
        self.grid.verticalScrollBar().valueChanged.connect(
            lambda _v: QTimer.singleShot(50, self._request_visible_thumbs)
        )
        self.grid.openRequested.connect(self._open_photo)
        self.grid.sectionOpenRequested.connect(self._open_folder_in_explorer)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._on_grid_context_menu)

        self.photo_page = PhotoPage(self.model)
        self.photo_page.backRequested.connect(self._back_to_library)
        self.photo_page.currentIndexChanged.connect(self._on_photo_index_changed)
        self.photo_page.photoEdited.connect(self._on_photo_edited)
        self.pages.addWidget(self.photo_page)

        self._current_folder: str | None = None
        self._current_tag = ""  # выбранный тег панели ('' — не выбран)
        self._all_tags_view = False  # лента «Все теги» (только фото с тегами)
        self._dup_page = None  # страница «Поиск дубликатов» (лениво)
        self._dup_phase = ""
        self._page_before_dup = None
        self._sort = "name"
        self._sort_desc = False
        self._folder_sort = "name"
        self._folder_sort_desc = False
        self._thumb_size_key = "medium"
        self._thumb_size_px = 256
        self._search_text = ""
        self._search_folders: set[str] = set()
        self._search_match_counts: dict[str, int] = {}
        self._search_sel_model = None
        self._selected_paths: list[str] = []
        self._view_elapsed = 0.0
        self._startup_done = False
        self._failed_thumbs: set[str] = set()
        self._folder_aggregates = None  # кэш счётчиков/размеров/дат папок
        self._aggregates_thread = None
        self._maintenance_threads = []
        self._menu_jobs: list[_MenuJobThread] = []
        self._closing = False
        self._aggregates_lock = threading.Lock()
        self._aggregates_refresh_pending = False
        # фильтрация дерева по результатам поиска
        # фоновое авто-обновление базы
        self._pending_select_root: str | None = None
        self._scanning_roots: set[str] = set()
        self._scan_modes: dict[str, bool] = {}  # корень → идёт полное сканирование
        self._scan_visited: dict[str, int] = {}  # корень → сколько папок пройдено
        self._reading_dirs: set[str] = set()  # папки, читаемые быстрым сканом
        self._last_scan_done = ""
        self._last_hash_done = ""
        self._scan_ctrl = ScanController(
            self.settings, self.catalog, self._scan_root, parent=self
        )
        self._apply_scan_settings()
        # автоскан/хеширование запускаются в _startup_load (после показа окна)

        self.setAcceptDrops(True)
        status = QStatusBar()
        self.setStatusBar(status)
        # индикатор фонового обновления базы (только текст; прогресс-бар
        # дублируется в «Очереди задач», поэтому здесь его нет)
        self._scan_lbl = QLabel("")
        status.addPermanentWidget(self._scan_lbl)
        self._task_queue = _TaskQueuePanel(self)
        self._task_queue.taskCancelled.connect(self._on_task_cancelled)
        self._task_queue.taskPauseRequested.connect(self._on_task_pause_requested)
        self._task_queue.closed.connect(self._on_task_queue_closed)
        self._task_queue.hide()
        self._hash_done_total = (0, 0)
        # пользователь отменил хеширование из очереди: не запускать его снова
        # автоматически после окончания сканирования
        self._hash_cancel_requested = False
        self._hash_svc = HashService(self.catalog)
        self._hash_svc.progress.connect(self._on_hash_progress)
        self._hash_svc.stateChanged.connect(self._on_hash_state)
        # первый запуск хеширования — после показа окна (_startup_load)

    def _restore_state(self):
        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(QByteArray(geometry))
            # защита от повреждённой/нулевой геометрии (окно 10x10 и т.п.)
            if self.width() < 400 or self.height() < 300:
                self.resize(1280, 800)
                self.settings.remove("geometry")
        splitter_state = self.settings.value("splitter")
        if splitter_state:
            self.splitter.restoreState(QByteArray(splitter_state))
        tree_mode = self.settings.value("tree_mode", "tree")
        if tree_mode not in ("list", "tree", "tag"):
            tree_mode = "tree"
        # явным вызовом: setCurrentItem не дёргает callback переключателя
        self._set_tree_mode(tree_mode)
        self._folder_sort = self.settings.value("folder_sort", "name")
        if self._folder_sort not in ("name", "count", "size", "date"):
            self._folder_sort = "name"
        self._folder_sort_desc = str(self.settings.value("folder_sort_dir", "asc")) == "desc"
        for k, act in self._folder_sort_actions.items():
            act.setChecked(k == self._folder_sort)
        self._folder_asc_act.setChecked(not self._folder_sort_desc)
        self._folder_desc_act.setChecked(self._folder_sort_desc)
        # размер карточек тоже запоминаем: при сбросе на «medium» ключи
        # миниатюр не совпали бы с кэшем другого размера — вся сетка
        # ушла бы на перегенерацию из оригиналов при каждом запуске
        thumb_size = self.settings.value("thumb_size", "medium")
        if thumb_size in ("small", "medium", "large", "huge"):
            self._set_thumb_size(thumb_size, refresh=False)
        # сортировка ленты («Вид»): только значение и галочка — перезагрузку
        # не делаем, стартовый _load_overview() уже отработает с ним
        sort = self.settings.value("sort", "name")
        if sort in ("name", "date", "size"):
            self._sort = sort
            for k, act in self._sort_actions.items():
                act.setChecked(k == sort)
        self._sort_desc = str(self.settings.value("sort_dir", "asc")) == "desc"
        self._sort_asc_act.setChecked(not self._sort_desc)
        self._sort_desc_act.setChecked(self._sort_desc)
        # Папка, открытая в прошлый раз: closeEvent её сохраняет, но раньше
        # никто не читал — при каждом запуске показывался «Все фото».
        saved_folder = self.settings.value("current_folder", "")
        self._restored_folder = (
            str(saved_folder) if saved_folder and os.path.isdir(str(saved_folder)) else None
        )
        # Перестройка дерева (тысячи папок) откладывается до показа окна,
        # иначе старт виснет на несколько секунд.
        self._restore_tree_pending = True

    def _set_tree_mode(self, mode: str):
        """Режим левой панели: список папок / древо папок / теги."""
        if mode not in ("list", "tree", "tag"):
            mode = "tree"
        self.settings.setValue("tree_mode", mode)
        self.settings.sync()
        # setCurrentItem не вызывает callback — рекурсии нет
        self.tree_mode_switch.setCurrentItem(mode)
        if mode == "tag":
            self.panel_stack.setCurrentWidget(self.tag_panel)
            self._panel_title.setText("Теги")
        else:
            self.tree.setMode(mode)
            self.panel_stack.setCurrentWidget(self.tree)
            self._panel_title.setText("Папки")

    def _set_folder_sort(self, key: str):
        """Сортировка папок из меню «Вид → Папки» (+ сохранение в настройках)."""
        if key not in ("name", "count", "size", "date"):
            key = "name"
        self._folder_sort = key
        self.settings.setValue("folder_sort", key)
        self.settings.sync()
        for k, act in self._folder_sort_actions.items():
            act.setChecked(k == key)
        self._refresh_tree_counts()

    def _set_folder_sort_dir(self, desc: bool):
        """Направление сортировки папок из меню «Вид → Папки»."""
        self._folder_sort_desc = desc
        self.settings.setValue("folder_sort_dir", "desc" if desc else "asc")
        self.settings.sync()
        self._folder_asc_act.setChecked(not desc)
        self._folder_desc_act.setChecked(desc)
        self._refresh_tree_counts()

    def _set_theme(self, key: str):
        """Переключить тему оформления (светлая/тёмная) и сохранить выбор."""
        if key not in ("dark", "light"):
            key = "dark"
        self.settings.setValue("theme", key)
        self.settings.sync()
        palette = theme.set_theme(key)
        self.setStyleSheet(theme.build_qss(palette))
        try:
            setFluentTheme(
                FluentTheme.LIGHT if key == "light" else FluentTheme.DARK
            )
            setFluentThemeColor(palette["accent"])
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        # подложка просмотрщика и дерево перечитывают палитру сами,
        # но фон QGraphicsView задаётся один раз — обновляем явно
        self.photo_page.applyTheme()
        try:
            self._task_queue.apply_theme()
        except Exception:
            logger.debug("task queue theme update failed", exc_info=True)
        dup_page = getattr(self, "_dup_page", None)
        if dup_page is not None:
            try:
                dup_page.applyTheme()
            except Exception:
                logger.debug("duplicates theme update failed", exc_info=True)
        # дерево: пересобрать иконки/цвета под новую палитру
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)
        # дерево-режим списка рисует иконки режимов в заголовке панели
        for k, icon in (
            ("list", list_icon()),
            ("tree", tree_icon()),
            ("tag", tag_icon()),
        ):
            item = self.tree_mode_switch.widget(k)
            if item is not None:
                item.setIcon(icon)
        for k, act in self._theme_actions.items():
            act.setChecked(k == key)

    def _optimize_database(self):
        """Тот же фоновый путь, что и кнопка в Настройках: без модального диалога."""
        self._run_with_progress("optimize", None, "Оптимизация базы данных")

    def _check_memory_pressure(self):
        try:
            if self.model.thumb_cache.check_memory_pressure(1500.0):
                self.statusBar().showMessage("Кэш миниатюр очищен (давление памяти)", 5000)
        except Exception:
            logger.debug("memory pressure check failed", exc_info=True)

    def _start_menu_job(self, job_id: str, fn, *args):
        """Запустить тяжёлую работу из меню вне UI-потока."""
        if any(t.job_id == job_id and t.isRunning() for t in self._menu_jobs):
            return
        thread = _MenuJobThread(job_id, fn, args, self)
        thread.jobDone.connect(self._on_menu_job_done)
        thread.jobFailed.connect(self._on_menu_job_failed)
        thread.finished.connect(lambda t=thread: self._menu_jobs.remove(t) if t in self._menu_jobs else None)
        self._menu_jobs.append(thread)
        thread.start()

    def _on_menu_job_done(self, job_id: str, result):
        if self._closing:
            return
        if job_id == "compress_thumbs":
            self.statusBar().showMessage(f"Сжато миниатюр: {result}", 5000)

    def _on_menu_job_failed(self, message: str):
        if not self._closing:
            QMessageBox.warning(self, "Операция", f"Не удалось выполнить: {message}")

    def _compress_old_thumbs(self):
        from app.imaging import compress_old_thumbs
        self.statusBar().showMessage("Сжатие старых миниатюр…", 5000)
        self._start_menu_job("compress_thumbs", compress_old_thumbs, self.thumbs_dir, 30)

    def _backup_now(self):
        self._backup_service.backup_now()
        self.statusBar().showMessage("Бэкап запущен…", 3000)

    def _restore_backup(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        path, _ = QFileDialog.getOpenFileName(
            self, "Выбрать файл бэкапа БД", str(Path.home()), "SQLite DB (*.db)"
        )
        if not path:
            return
        reply = QMessageBox.question(
            self, "Восстановление",
            "Восстановить БД из выбранного файла? Приложение будет закрыто. "
            "Текущая БД будет перезаписана.",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        # создаём резервную копию текущей БД перед восстановлением
        try:
            self.catalog.backup()
        except Exception:
            logger.debug("pre-restore backup failed", exc_info=True)
        # заменяем файлы
        import shutil
        data_dir = self.data_dir
        try:
            shutil.copy2(path, data_dir / "catalog.db")
            # similarity: попробовать рядом
            sim_src = Path(path).with_name(Path(path).stem.replace("catalog", "similarity") + ".db")
            if sim_src.exists():
                shutil.copy2(sim_src, data_dir / "similarity" / "similarity.db")
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка", f"Не удалось восстановить: {exc}")
            return
        QMessageBox.information(self, "Готово", "БД восстановлена. Приложение закроется.")
        self.close()

    def _cleanup_empty_dirs(self):
        # collect roots
        roots = self.catalog.list_roots()
        if not roots:
            QMessageBox.information(self, "Нет корней", "Сначала добавьте папки через «Менеджер папок…»")
            return
        reply = QMessageBox.question(
            self,
            "Удаление пустых директорий",
            "Удалить пустые папки во всех отслеживаемых папках?\n"
            "Файлы не затрагиваются.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        root_paths = [r["path"] for r in roots]
        # поиск пустых папок может идти по тысячам каталогов — в фоне
        self._run_with_progress("cleanup_empty", root_paths, "Поиск пустых директорий")

    def _on_cleanup_finished(self, removed: list[str], failed: list[str], show_report: bool = True):
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after cleanup", exc_info=True)
            self._rebuild_tree()
            self.statusBar().showMessage(
                f"Удалено пустых папок: {len(removed)}", 8000
            )
        if show_report:
            CleanupReportDialog(removed, failed, self).exec()

    def _startup_load(self):
        # таймер старта мог сработать уже во время закрытия: внутри closeEvent
        # есть processEvents(), который доставляет отложенные таймеры. Повторная
        # загрузка дерева/папки после stop()/wait() оставляет работающий QThread
        # и роняет процесс на выходе (подтверждено регрессом test_tree_empty).
        if self._closing or self._startup_done:
            return
        self._startup_done = True
        # восстановить дерево папок
        if self._restore_tree_pending:
            self._restore_tree_pending = False
            self._rebuild_tree()
        # загрузить обзор, только если пользователь ещё ничего не открыл
        if (
            self._current_folder is None
            and not self._search_text.strip()
            and not self._current_tag
        ):
            saved = getattr(self, "_restored_folder", None)
            if saved:
                self._current_folder = saved
                if not self.tree.select_path(saved):
                    # папки нет в дереве (например, она вне корней) — грузим
                    # напрямую, чтобы состояние ленты всё равно восстановилось
                    self._on_folder_selected(saved)
            else:
                self._load_overview()
        # автоскан
        cfg = scan_settings.load(self.settings)
        if cfg["scan/startup"]:
            QTimer.singleShot(cfg["scan/startup_delay_s"] * 1000, lambda: self._scan_all(False))
        # периодический скан
        self._scan_ctrl.apply_settings()
        # хеширование: если идёт скан — запустится после его завершения (_on_root_folders_scanned).
        # Если скана нет (отключён или корней нет) — стартуем с небольшой задержкой сами.
        if not cfg["scan/startup"] or not self.catalog.list_roots():
            QTimer.singleShot(5000, self._maybe_start_hashing)

    def _rebuild_tree(self):
        if self._closing:
            return
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)

    def _visible_folders(self) -> list[dict]:
        roots = self.catalog.list_roots()
        if not roots:
            return []
        root_paths = [r["path"] for r in roots]
        all_folders = self.catalog.get_folders()
        visible = []
        for f in all_folders:
            p = f["path"]
            if any(_is_under(p, r) for r in root_paths):
                visible.append(f)
        return visible

    def _refresh_tree_counts(self):
        folders = self._visible_folders()
        if folders:
            self.tree.rebuild(folders, self._folder_sort, self._folder_sort_desc)
            if self._current_folder:
                self.tree.select_path(self._current_folder)

    def _load_overview(self):
        if self._closing:
            return
        self._current_folder = None
        self._current_tag = ""
        self._all_tags_view = False
        self._search_text = ""
        self._search_ctrl.cancel()
        self._clear_tree_selection()
        self.tag_panel.selectTagSilently("")
        self._panel_title.setText("Все фото")
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._update_scan_indicator()
        self._lib_ctrl.load_overview(self._sort, self._sort_desc)

    def _back_to_all_folders(self):
        """Вернуться из папки/тега/поиска к обзору «Все папки»."""
        self._search_text = ""
        if hasattr(self, "search"):
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self._load_overview()

    def _clear_tree_selection(self):
        self.tree.clearSelection()
        self.tree.setCurrentIndex(QModelIndex())

    def _update_stats_label(self):
        photos = self.model.photoList()
        if not photos:
            self.stats_label.setText("")
            return
        text = feed_mod.stats_text(photos, self._view_elapsed)
        total = self.model.totalCount()
        if total > len(photos):
            text = f"{text}  ·  загружено {len(photos)} из {total}"
        self.stats_label.setText(text)

    def _update_scan_indicator(self):
        if self._reading_dirs:
            self._scan_lbl.setText("Чтение папки…")
        elif self._scanning_roots:
            roots = ", ".join(sorted(self._scanning_roots))
            self._scan_lbl.setText(f"Сканирование: {roots}")
        elif self._last_scan_done:
            self._scan_lbl.setText(f"Сканирование завершено: {self._last_scan_done}")
        else:
            self._scan_lbl.setText("")

    def _on_model_about_to_reset(self):
        self._selected_paths.clear()

    def _on_model_reset_restore(self):
        self._update_stats_label()

    def _on_folder_selected(self, path: str):
        if self._closing:
            return
        self._current_folder = path
        self._current_tag = ""
        self._all_tags_view = False
        self._search_text = ""
        self.tag_panel.selectTagSilently("")
        self._panel_title.setText(os.path.basename(os.path.normpath(path)) or path)
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._lib_ctrl.on_folder_selected(path, self._sort, self._sort_desc)

    def _apply_folder_view(self, path, first_page, total, sections, pager):
        """Применить результат фоновой загрузки папки (первая страница)."""
        if path != self._current_folder:
            return  # ответ устаревшего запроса
        self.model.setVirtualSource(pager, total, async_fetch=True)
        self.model.setSections(sections or {})
        self._update_stats_label()
        # T5.2: приоритет хеширования — фото открытой папки
        try:
            self._hash_svc.set_priority_paths(
                [p["path"] for p in first_page if isinstance(p, dict)]
            )
        except Exception:
            logger.debug("set_priority_paths failed", exc_info=True)
        self._request_visible_thumbs()

    def _apply_overview(self, photos, sections):
        if self._current_folder or self._current_tag or self._search_text.strip():
            return  # пользователь уже ушёл из обзора
        self.model.setPhotos(photos)
        self.model.setSections(sections or {})
        self._update_stats_label()

    def _apply_tag_view(self, title, photos):
        if self._current_folder or not (self._current_tag or self._all_tags_view):
            return
        self.model.setPhotos(photos)
        self.model.setSections({})
        self._panel_title.setText(title)
        self._update_stats_label()

    def _load_folder(self, path: str, scan: bool = True):
        """Показать папку из базы и (по умолчанию) обновить её быстрым сканом."""
        self._on_folder_selected(path)
        if not scan:
            return
        if path in self._reading_dirs:
            return
        self._reading_dirs.add(path)
        self._scan_lbl.setText("Чтение папки…")
        # Trigger a fast scan (full=False)
        self._scan_root(path, full=False, select=False)

    def _on_tag_selected(self, tag: str):
        if self._closing:
            return
        self._current_tag = tag
        self._current_folder = None
        self._search_text = ""
        if hasattr(self, "search") and self.search.text():
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        if tag:
            self._all_tags_view = False
            title = f"Тег: {tag}"
            self.statusBar().showMessage(f"Тег: {tag}", 5000)
        else:
            self._all_tags_view = True
            title = "Все теги"
            self.statusBar().showMessage("Все теги: только помеченные фото", 5000)
        self._panel_title.setText(title)
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._lib_ctrl.on_tag_selected(tag, self._sort, self._sort_desc, self._all_tags_view)

    def _on_tags_changed(self):
        # перерисовать дерево тегов
        self.tag_panel.refresh()
        # активный тег мог быть удалён/переименован — вернуться к обзору
        if self._current_tag:
            names = {name for name, _count in self.catalog.list_tags()}
            if self._current_tag not in names:
                self._current_tag = ""
                self._all_tags_view = False
                self.tag_panel.selectTagSilently("")
                self._load_overview()

    def _tags_for_selected(self):
        """Ctrl+T / пункт меню: теги для выделенных фото."""
        paths = self._selected_photo_paths()
        if not paths:
            self.statusBar().showMessage(
                "Выделите фото, чтобы назначить теги", 5000
            )
            return
        self._open_tags_dialog(paths)

    def _open_folder_dialog(self):
        d = QFileDialog.getExistingDirectory(self, "Открыть папку", str(Path.home()))
        if d:
            self._add_root(d)

    def _add_root(self, path: str):
        self.catalog.add_root(path)
        self._rebuild_tree()
        self.tree.select_path(path)
        # запустить скан сразу
        self._scan_root(path, full=False)

    def _scan_root(self, root: str, full: bool = False, select: bool = True):
        if root in self._scanning_roots:
            return
        if select:
            # открытие папки пользователем делает её отслеживаемым корнем
            root_n = os.path.normpath(root)
            known = {os.path.normpath(r["path"]) for r in self.catalog.list_roots()}
            if root_n not in known:
                self.catalog.add_root(root_n, "always")
                self._rebuild_tree()
        self._scanning_roots.add(root)
        self._scan_modes[root] = full
        self._scan_visited[root] = 0
        # Показать результат скана в сетке, только если пользователь ещё не
        # выбрал папку (фоновый авто-скан не должен перехватывать выбор).
        if select and self._current_folder is None:
            self._pending_select_root = root
        self._update_scan_indicator()
        QMetaObject.invokeMethod(
            self._worker, "scanRoot", Qt.ConnectionType.QueuedConnection,
            Q_ARG(str, root), Q_ARG(bool, full),
        )
        self._task_queue.add_task("scan", f"Сканирование: {root}", priority=TaskPriority.HIGH, pausable=True)

    def _auto_scan(self):
        """Фоновое обновление корней в режиме «сканировать всегда»."""
        self._scan_ctrl.auto_scan()

    def _scan_all(self, full: bool):
        if self._closing:
            return
        roots = self.catalog.list_roots()
        if not roots:
            return
        for r in roots:
            self._scan_root(r["path"], full)
        self._task_queue.add_task("scan", "Полное сканирование" if full else "Быстрое сканирование", priority=TaskPriority.HIGH, pausable=True)

    def _on_folder_scanned(self, root: str, folders: dict[str, int]):
        self.catalog.replace_root_scan(root, folders)
        self._scan_visited[root] = len(folders)
        self._task_queue.update_task("scan", self._scan_visited[root], 0, f"Сканирование: {root} · папок: {len(folders)}")
        self._rebuild_tree()
        # Если открыта папка внутри этого корня — подтянуть изменения с диска
        # (новые фото/подпапки). Поиск и лента тегов не перетираются.
        cur = self._current_folder
        if (
            cur
            and not self._search_text.strip()
            and not self._current_tag
            and not self._all_tags_view
            and (
                os.path.normpath(cur) == os.path.normpath(root)
                or _is_under(cur, root)
            )
        ):
            self._reload_current_folder()
        elif (
            not cur
            and not self._pending_select_root
            and not self._search_text.strip()
            and not self._current_tag
            and not self._all_tags_view
        ):
            # обзор открыт — подтянуть новые фото из просканированного корня
            self._load_overview()

    def _reload_current_folder(self):
        """Перечитать фото открытой папки, сохранив состояние поиска/тегов."""
        if self._closing or not self._current_folder:
            return
        self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc)

    def _on_root_folders_scanned(self, root: str):
        self._scanning_roots.discard(root)
        self._scan_modes.pop(root, None)
        self._scan_visited.pop(root, None)
        self._reading_dirs.discard(root)
        self._last_scan_done = root
        self._update_scan_indicator()
        self._task_queue.remove_task("scan")
        # показать просканированную папку, если её ждали (открытие/добавление)
        pending = self._pending_select_root
        if pending and os.path.normpath(pending) == os.path.normpath(root):
            self._pending_select_root = None
            if self._current_folder is None and not self.tree.select_path(pending):
                # папки может не быть в дереве (например, сканирование вне
                # отслеживаемых корней) — показать её содержимое напрямую
                self._on_folder_selected(pending)
        if not self._scanning_roots:
            if self._hash_cancel_requested or not self._hash_enabled():
                self._task_queue.remove_task("hash")
            elif not self._hash_svc.running:
                self._maybe_start_hashing()

    def _on_photos_scanned(self, root: str, photos: list):
        count = len(photos or [])
        self._task_queue.update_task("scan", count, 0, f"Сканирование: {root} · фото: {count}")

    def _on_thumb_requested(self, path: str, existing: str = "", size: int = 0):
        size = size or self._thumb_size_px
        photo = self.catalog.get_photo(path) or {}
        mtime = photo.get("mtime") or 0
        if not mtime:
            try:
                mtime = int(os.stat(path).st_mtime)
            except OSError:
                mtime = 0
        dest = thumb_dest_for(self.thumbs_dir, path, mtime, size)
        # готовый кэш нужного размера — показать сразу
        if existing == dest and os.path.exists(dest):
            pm = QPixmap(dest)
            if not pm.isNull():
                self.model.setThumb(path, dest, 0, 0, "")
                return
        # кэш крупнее запрошенного — уменьшать из оригинала не нужно
        if existing and existing != dest and os.path.exists(existing):
            pm = QPixmap(existing)
            if not pm.isNull() and max(pm.width(), pm.height()) >= size:
                self.model.setThumb(path, existing, 0, 0, "")
                return
        preview_pct = as_int(self.settings.value("video/preview_pct", 10), 10)
        self._worker.makeThumb(path, dest, size, preview_pct)

    def _on_thumb_ready(
        self,
        path: str,
        thumb_path: str,
        width: int = 0,
        height: int = 0,
        exif_dt: str = "",
        _size: int = 0,
    ):
        try:
            self.catalog.update_photo_meta(
                path,
                width or None,
                height or None,
                exif_dt or None,
                thumb_path,
            )
        except Exception:
            # БД может быть занята/недоступна — превью всё равно показываем,
            # следующий скан допишет метаданные.
            logger.debug("catalog meta update failed for %s", path, exc_info=True)
        # Update model's thumb cache
        self.model.setThumb(path, thumb_path, width, height, exif_dt)

    def _on_thumb_failed(self, path: str):
        self._failed_thumbs.add(path)

    def _on_thumb_cancelled(self, path: str):
        pass

    def _on_worker_progress(self, *args):
        # Handle both signal emission (single string) and direct calls (done, total, msg)
        if len(args) == 1 and isinstance(args[0], str):
            # Signal emission: just a message
            msg = args[0]
            self._task_queue.update_task("scan", 0, 0, msg)
        elif len(args) >= 3:
            # Direct call: done, total, msg
            done, total, msg = args[0], args[1], args[2]
            self._task_queue.update_task("scan", done, total, msg)

    def _request_visible_thumbs(self):
        viewport_rect = self.grid.viewport().rect()
        if viewport_rect.isEmpty():
            return
        first = self.grid.indexAt(viewport_rect.topLeft())
        if not first.isValid():
            # точный угол часто попадает в промежуток между ячейками
            first = self.grid.indexAt(viewport_rect.center())
        if not first.isValid():
            return

        visible: list[dict] = []
        last_row = first.row()
        row = first.row()
        total = self.model.rowCount()
        while row < total:
            idx = self.model.index(row, 0)
            cell = self.grid.visualRect(idx)
            if cell.isValid() and cell.top() > viewport_rect.bottom():
                break
            if cell.isValid() and cell.intersects(viewport_rect):
                photo = self.model.photoAt(row)
                if photo:
                    visible.append(photo)
                last_row = row
            row += 1

        self.model.request_thumbs(visible)
        # Следующая страница — только когда пользователь подошёл к концу
        # списка. Раньше prefetch вызывался на каждое событие скролла, а
        # fetchMore сам себя перезапускал — в итоге грузилась вся выборка.
        if last_row >= total - 20:
            try:
                self.model.prefetch_next()
            except Exception:
                logger.debug("prefetch failed", exc_info=True)

    def _open_photo(self, row: int):
        self._task_queue._viewer_active = True
        self._task_queue.hide()
        self.pages.setCurrentWidget(self.photo_page)
        self.photo_page.open(row)

    def _back_to_library(self):
        # Photos viewed in the carousel must not stay selected in the grid
        self.grid.clearSelection()
        self.grid.setCurrentIndex(QModelIndex())
        self._task_queue._viewer_active = False
        if self._task_queue._tasks:
            self._task_queue.show()
        self.pages.setCurrentWidget(self.pages.widget(0))

    def _on_photo_index_changed(self, idx: int):
        # Move the current item without selecting it: selection is reserved
        # for explicit user actions in the grid and survives the carousel.
        model = self.grid.model()
        if model:
            index = model.index(idx, 0)
            if index.isValid():
                self.grid.selectionModel().setCurrentIndex(
                    index,
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )

    def _on_photo_edited(self, path: str):
        """Файл перезаписан редактором: обновить модель, БД и пересоздать превью."""
        try:
            st = os.stat(path)
            size, mtime = int(st.st_size), int(st.st_mtime)
        except OSError:
            logger.debug("edited file vanished: %s", path, exc_info=True)
            return
        # экспорт создаёт НОВЫЙ файл: без строки в каталоге он не появится
        # в сетке и не будет найден поиском
        try:
            self.catalog.upsert_photos([{
                "path": path,
                "folder": os.path.dirname(path),
                "name": os.path.basename(path),
                "size": size,
                "mtime": mtime,
            }])
        except Exception:
            logger.warning("could not add edited file to catalog: %s", path, exc_info=True)
        old_thumb = self.model.invalidatePhoto(path, size, mtime)
        if old_thumb:
            try:
                os.remove(old_thumb)
            except OSError:
                logger.debug("could not remove old thumb %s", old_thumb, exc_info=True)
        try:
            self.catalog.update_photo_stat(path, size, mtime)
        except Exception:
            logger.debug("catalog stat update failed for %s", path, exc_info=True)
        self._update_stats_label()
        if self._current_folder and not self._search_text.strip():
            self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc)

    def _open_folder_in_explorer(self, path: str):
        path = os.path.normpath(path)
        is_file = os.path.isfile(path)
        if sys.platform == "win32":
            prog = "explorer.exe"
            args = ["/select,", path] if is_file else [path]
        elif sys.platform == "darwin":
            prog = "open"
            args = ["-R", path] if is_file else [path]
        else:
            prog = "xdg-open"
            args = [os.path.dirname(path) if is_file else path]
        try:
            QProcess.startDetached(prog, args)
        except Exception:
            logger.debug("could not open %s in explorer", path, exc_info=True)

    def _delete_selected(self):
        paths = self._selected_photo_paths()
        if not paths:
            return
        reply = QMessageBox.question(
            self, "Удалить",
            f"Удалить {len(paths)} файл(ов) в корзину?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        succeeded, failed = move_to_recycle_bin(paths)
        for p in succeeded:
            try:
                old_thumb = self.catalog.remove_photo(p)
            except Exception:
                logger.debug("remove_photo failed for %s", p, exc_info=True)
                old_thumb = None
            if old_thumb:
                try:
                    os.remove(old_thumb)
                except OSError:
                    logger.debug("could not remove thumb %s", old_thumb, exc_info=True)
        if succeeded:
            self.statusBar().showMessage(f"В Корзину: {len(succeeded)}", 6000)
        if failed:
            self.statusBar().showMessage(
                f"В Корзину: {len(succeeded)}, не удалось: {len(failed)}", 6000
            )
        # обновить текущее представление и дерево
        try:
            self._refresh_tree_counts()
        except Exception:
            logger.debug("tree refresh after delete failed", exc_info=True)
        if self._current_folder:
            self._reload_current_folder()
        elif self._search_text.strip():
            self._on_search(self._search_text)
        elif self._current_tag or self._all_tags_view:
            self._on_tag_selected(self._current_tag)
        else:
            self._load_overview()

    def _on_grid_context_menu(self, pos):
        # Ensure selection on right-click
        ensure_selection_on_right_click(
            self.grid,
            pos,
            self.grid.indexAt,
            self.grid.selectionModel(),
        )
        
        index = self.grid.indexAt(pos)
        if not index.isValid() or index.data(self.model.RowKindRole) != ROW_PHOTO:
            return

        path = self.model.data(index, self.model.PathRole)
        selected = self._selected_photo_paths() or ([path] if path else [])

        menu = ContextMenuFactory.create_photo_grid_menu(
            self,
            on_open_folder=lambda: self._open_folder_in_explorer(
                os.path.dirname(path)
            ) if path else None,
            on_tags=lambda: self._open_tags_dialog(selected),
            on_delete=self._delete_selected,
            on_rename=lambda: self._rename_photo(path),
        )
        _safe_exec(menu, self.grid.mapToGlobal(pos))

    def _selected_photo_paths(self) -> list[str]:
        """Пути выделенных фото (без заголовков/разделителей), в порядке сетки."""
        out: list[str] = []
        seen: set[str] = set()
        for idx in self.grid.selectedIndexes():
            if idx.column() != 0:
                continue
            if idx.data(self.model.RowKindRole) != ROW_PHOTO:
                continue
            p = idx.data(self.model.PathRole)
            if p and p not in seen:
                seen.add(p)
                out.append(p)
        return out

    def _move_selected_to_folder(self):
        """Move selected photos to a target folder."""
        selected = self.grid.selectedIndexes()
        if not selected:
            return
        
        paths = []
        for idx in selected:
            if idx.column() == 0:
                path = self.model.data(idx, self.model.PathRole)
                if path:
                    paths.append(path)
        
        if not paths:
            return
        
        target = QFileDialog.getExistingDirectory(self, "Выберите папку назначения")
        if not target:
            return
        
        moves = []
        failed = 0
        for src in paths:
            src_p = Path(src)
            if not src_p.exists() or not src_p.is_file():
                continue
            if os.path.normpath(str(src_p.parent)) == os.path.normpath(target):
                continue
            dest = Path(target) / src_p.name
            if dest.exists():
                stem, suffix = src_p.stem, src_p.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(src_p), str(dest))
                moves.append((str(src_p), str(dest)))
            except OSError:
                failed += 1
        
        if failed:
            QMessageBox.warning(self, "Перемещение", f"Не удалось переместить: {failed}")
        
        if not moves:
            return
        
        if not self._commit_file_moves(moves):
            self._refresh_current_view()
            return
        self._rebuild_tree()
        self._refresh_current_view()

    def _commit_file_moves(self, moves: list[tuple[str, str]]) -> bool:
        """Переписать перемещения в каталог; при сбое вернуть файлы на место.

        Файлы уже физически перемещены ``shutil.move``. Если запись в БД
        не удалась, оставлять файлы по новым путям нельзя: каталог продолжает
        ссылаться на старые пути, и photos расходятся с диском.
        """
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
            return True
        except Exception:
            logger.warning(
                "move_photos failed for %d moves — rollback files", len(moves), exc_info=True
            )
            restored = 0
            for src, dest in moves:
                try:
                    if os.path.exists(dest) and not os.path.exists(src):
                        shutil.move(dest, src)
                        restored += 1
                except OSError:
                    logger.warning("could not roll back %s -> %s", dest, src, exc_info=True)
            QMessageBox.warning(
                self,
                "Перемещение",
                f"Не удалось обновить каталог. Файлы возвращены: {restored} из {len(moves)}. "
                "Повторите операцию.",
            )
            return False

    def _on_search_text_changed(self, text: str):
        self._search_text = text
        # Пустое поле — мгновенно выходим из поиска, не дожидаясь дебаунса
        if not text.strip():
            self._search_timer.stop()
            self._flush_search()
        else:
            self._search_timer.start()

    def _flush_search(self):
        text = self._search_text.strip()
        if not text:
            self._load_overview()
            return
        self._current_folder = None
        self._current_tag = ""
        self._all_tags_view = False
        self.tag_panel.selectTagSilently("")
        self._clear_tree_selection()
        self._panel_title.setText(f"Поиск: {text}")
        self.stack.setCurrentWidget(self.grid)
        self.stats_bar.show()
        self._search_ctrl.schedule(text, self._sort, self._sort_desc)

    def _on_search(self, text: str):
        """Совместимость: делегирует в контроллер."""
        self._search_text = (text or "").strip()
        self._flush_search()

    def _apply_search_results(self, text, photos, sections):
        if not self._search_text.strip() or text != self._search_text.strip():
            return  # ответ устаревшего поиска
        self._search_folders = self._search_ctrl.search_folders
        self._search_match_counts = self._search_ctrl.search_match_counts
        self.model.setPhotos(photos)
        self.model.setSections(sections or {})
        self._update_stats_label()
        if len(photos) >= SEARCH_MAX_RESULTS:
            self.statusBar().showMessage(
                f"Показаны первые {SEARCH_MAX_RESULTS} результатов (всего больше)", 8000
            )

    def _on_size_slider(self, value: int):
        keys = ("small", "medium", "large", "huge")
        self._set_thumb_size(keys[value])

    def _set_thumb_size(self, key: str, refresh: bool = True):
        if key not in ("small", "medium", "large", "huge"):
            return
        self._thumb_size_key = key
        self.settings.setValue("thumb_size", key)
        self.settings.sync()
        sizes = {"small": 128, "medium": 256, "large": 400, "huge": 512}
        self._thumb_size_px = sizes[key]
        self.model.thumb_size = self._thumb_size_px
        self.grid.setCardSize(key)
        act = getattr(self, "_size_actions", {}).get(key)
        if act is not None:
            act.setChecked(True)
        self.size_slider.blockSignals(True)
        self.size_slider.setValue(("small", "medium", "large", "huge").index(key))
        self.size_slider.blockSignals(False)
        if refresh:
            self.model.thumb_cache.clear()
            self._request_visible_thumbs()

    def _set_sort(self, key: str):
        self._sort = key
        self.settings.setValue("sort", key)
        self.settings.sync()
        self._refresh_current_view()

    def _set_sort_dir(self, desc: bool):
        self._sort_desc = desc
        self.settings.setValue("sort_dir", "desc" if desc else "asc")
        self.settings.sync()
        self._refresh_current_view()

    def _refresh_current_view(self):
        """Перечитать текущий вид с новой сортировкой (всё — в фоне)."""
        if self.stack.currentWidget() is not self.grid:
            return
        text = self._search_text.strip()
        if text:
            self._search_ctrl.run_now(text, self._sort, self._sort_desc)
        elif self._current_folder:
            self._lib_ctrl.reload_current_folder(self._sort, self._sort_desc)
        elif self._current_tag or self._all_tags_view:
            self._lib_ctrl.on_tag_selected(
                self._current_tag, self._sort, self._sort_desc, self._all_tags_view
            )
        else:
            self._lib_ctrl.load_overview(self._sort, self._sort_desc)

    def _hash_enabled(self) -> bool:
        return bool(self.settings.value("hash/enabled", True))

    def _on_hash_toggled(self, enabled: bool):
        self.settings.setValue("hash/enabled", enabled)
        self.settings.sync()
        if enabled:
            # включение тумблера — это и есть команда «продолжай»: снимаем
            # прошлую отмену, иначе галочка выглядела бы мёртвой
            self._hash_cancel_requested = False
            if not self._hash_svc.running:
                self._maybe_start_hashing()
        elif self._hash_svc.running:
            self._hash_svc.stop()
            self._task_queue.remove_task("hash")

    def _maybe_start_hashing(self):
        if self._closing:
            return
        if self._hash_svc.running or not self._hash_enabled() or self._hash_cancel_requested:
            return
        self._hash_svc.start()
        self._task_queue.add_task("hash", "Хеширование", priority=TaskPriority.HIGH, pausable=True)

    def _on_hash_progress(self, done: int, total: int, current: str):
        if self._hash_cancel_requested:
            # запоздавший сигнал из уже остановленного потока
            return
        self._hash_done_total = (done, total)
        self._task_queue.update_task("hash", done, total, f"Обработано: {done} из {total}")

    def _on_hash_state(self, state: str):
        # HashService отдаёт running | paused | idle | error (см. hashservice.py)
        if state == "idle":
            self._task_queue.set_status("hash", "completed")
            self._task_queue.remove_task("hash")
            self._last_hash_done = time.strftime("%Y-%m-%d %H:%M")
        elif state == "error":
            self._task_queue.set_status("hash", "failed")
            self._task_queue.remove_task("hash")
            self.statusBar().showMessage("Хеширование прервано ошибкой (см. журнал)", 8000)
        elif state == "running":
            self._task_queue.set_status("hash", "running")
        elif state == "paused":
            self._task_queue.set_status("hash", "paused")

    def _rehash_all(self):
        if self._hash_svc.running:
            self._hash_svc.stop()
        self._hash_cancel_requested = False
        self.settings.setValue("hash/rebuild_only_new", False)
        self.settings.sync()
        self._hash_svc.start()
        self._task_queue.add_task("hash", "Полное хеширование", priority=TaskPriority.HIGH, pausable=True)

    def _reset_duplicates_cache(self):
        reply = QMessageBox.question(
            self, "Сбросить кэш дубликатов",
            "Удалить все сохранённые группы точных и похожих дубликатов из кэша базы данных?\nПоиск придётся запускать заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.catalog.clear_duplicate_cache()
        QMessageBox.information(self, "Готово", "Кэш дубликатов очищен")

    def _apply_scan_settings(self):
        self._scan_ctrl.apply_settings()

    def _open_settings(self):
        from app.i18n import LANGUAGES

        dlg = QDialog(self)
        dlg.setWindowTitle("Настройки")
        dlg.resize(560, 480)

        def start_operation(operation, param=None, title=""):
            # диалог настроек модальный: закрываем его перед долгой операцией,
            # иначе главное окно остаётся заблокированным на весь скан
            dlg.accept()
            self._run_with_progress(operation, param, title)

        layout = QVBoxLayout(dlg)
        tabs = QTabWidget()

        # --- Общие ---
        tab_general = QWidget()
        form_g = QFormLayout(tab_general)

        lang_combo = QComboBox()
        for code, name in LANGUAGES.items():
            lang_combo.addItem(name, code)
        current_lang = str(self.settings.value("ui/language", "ru"))
        idx = list(LANGUAGES.keys()).index(current_lang) if current_lang in LANGUAGES else 0
        lang_combo.setCurrentIndex(idx)
        form_g.addRow("Язык:", lang_combo)

        # Data directory with validation
        data_dir_row = QHBoxLayout()
        # Show actual default path if not set
        default_data_dir = str(Path.home() / ".photodesk")
        current_data_dir = str(self.settings.value("data_dir", ""))
        display_data_dir = current_data_dir if current_data_dir else default_data_dir
        self._data_dir_edit = LineEdit()
        self._data_dir_edit.setText(display_data_dir)
        self._data_dir_edit.setToolTip("Папка для хранения базы данных и кэша миниатюр")
        self._data_dir_edit.textChanged.connect(self._validate_data_dir)
        data_dir_btn = PushButton("Обзор…")

        def _browse():
            start_dir = self._data_dir_edit.text() or str(Path.home())
            d = QFileDialog.getExistingDirectory(self, "Папка данных", start_dir)
            if d:
                self._data_dir_edit.setText(d)

        data_dir_btn.clicked.connect(_browse)
        data_dir_row.addWidget(self._data_dir_edit, 1)
        data_dir_row.addWidget(data_dir_btn)
        form_g.addRow("Папка данных:", data_dir_row)

        # Store reference to OK button for enabling/disabling
        self._settings_ok_btn = None

        tabs.addTab(tab_general, "Общие")

        # --- Вид ---
        tab_view = QWidget()
        form_v = QFormLayout(tab_view)

        theme_combo = QComboBox()
        theme_combo.addItems(["Тёмная", "Светлая"])
        theme_combo.setCurrentIndex(0 if str(self.settings.value("theme", "dark")) == "dark" else 1)
        form_v.addRow("Тема:", theme_combo)

        thumb_combo = QComboBox()
        thumb_combo.addItems(["Маленькие", "Средние", "Большие", "Огромные"])
        ts = str(self.settings.value("thumb_size", "medium"))
        thumb_combo.setCurrentIndex({"small": 0, "medium": 1, "large": 2, "huge": 3}.get(ts, 1))
        form_v.addRow("Размер эскизов:", thumb_combo)

        sort_combo = QComboBox()
        sort_combo.addItems(["По имени", "По дате", "По размеру"])
        srt = str(self.settings.value("sort", "name"))
        sort_combo.setCurrentIndex({"name": 0, "date": 1, "size": 2}.get(srt, 0))
        form_v.addRow("Сортировка фото:", sort_combo)

        # Folder sorting options: ключ и направление — отдельными списками,
        # как в меню «Вид → Папки» (иначе выбор «По количеству/размеру» терялся
        # при нажатии «ОК», а «Порядок для папок» игнорировался).
        folder_sort_combo = QComboBox()
        folder_sort_combo.addItems(["По имени", "По количеству", "По размеру", "По дате"])
        fs = str(self.settings.value("folder_sort", "name"))
        folder_sort_combo.setCurrentIndex(
            {"name": 0, "count": 1, "size": 2, "date": 3}.get(fs, 0)
        )
        form_v.addRow("Сортировка папок:", folder_sort_combo)

        # Sort order for folders
        folder_order_combo = QComboBox()
        folder_order_combo.addItems(["По возрастанию", "По убыванию"])
        folder_order_combo.setCurrentIndex(1 if self._folder_sort_desc else 0)
        form_v.addRow("Порядок для папок:", folder_order_combo)

        # Sort order for files
        file_order_combo = QComboBox()
        file_order_combo.addItems(["По возрастанию", "По убыванию"])
        file_order_combo.setCurrentIndex(1 if self._sort_desc else 0)
        form_v.addRow("Порядок для файлов:", file_order_combo)

        tabs.addTab(tab_view, "Вид")

        # --- Типы файлов ---
        tab_ft = QWidget()
        ft_layout = QVBoxLayout(tab_ft)
        ft_layout.setContentsMargins(0, 0, 0, 0)
        ft_layout.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        ft_layout.addWidget(scroll)

        scroll_content = QWidget()
        scroll_content_layout = QVBoxLayout(scroll_content)
        scroll_content_layout.setContentsMargins(12, 12, 12, 12)
        scroll_content_layout.setSpacing(12)

        info = QLabel("Отметьте типы файлов, которые нужно показывать в библиотеке.")
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {theme.current()['muted']};")
        scroll_content_layout.addWidget(info)

        # Локальная копия настроек (транзакционность: применяется только при OK)
        raw = self.settings.value("file_types/enabled", "")
        if not raw:
            self._ft_enabled_temp = set(ALL_FILE_EXTS)
        else:
            self._ft_enabled_temp = set(x.strip().lower() for x in str(raw).split(",") if x.strip())

        self._ft_checks = {}
        self._ft_checks_by_group = {}
        self._ft_group_buttons = {}

        columns = QHBoxLayout()
        columns.setSpacing(8)
        for title, exts in FILE_TYPE_GROUPS.items():
            col = QVBoxLayout()
            col.setSpacing(4)
            header = QLabel(title)
            header.setStyleSheet("font-weight: bold;")
            col.addWidget(header)
            group_checks = []
            for ext in exts:
                cb = QCheckBox(ext)
                cb.setChecked(ext in self._ft_enabled_temp)
                cb.stateChanged.connect(self._ft_apply_enabled_temp)
                self._ft_checks[ext] = cb
                group_checks.append(cb)
                col.addWidget(cb)
            self._ft_checks_by_group[title] = group_checks

            btn = PushButton("Выделить всё")
            btn.setFixedHeight(24)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(lambda _=False, checks=group_checks, b=btn: self._ft_on_toggle_group(checks, b))
            self._ft_group_buttons[title] = btn
            for cb in group_checks:
                cb.stateChanged.connect(lambda _=0, checks=group_checks, b=btn: self._ft_update_toggle_text(checks, b))
            col.addStretch(1)
            col.addWidget(btn)

            w = QWidget()
            w.setLayout(col)
            columns.addWidget(w, 1)
        scroll_content_layout.addLayout(columns, 1)

        scroll.setWidget(scroll_content)
        tabs.addTab(tab_ft, "Типы файлов")

        # --- База данных ---
        tab_db = QWidget()
        db_layout = QVBoxLayout(tab_db)

        # Database info label
        self._db_info_label = QLabel()
        self._db_info_label.setWordWrap(True)
        self._db_info_label.setStyleSheet(f"color: {theme.current()['muted']}; font-size: 12px;")
        self._update_db_info_label()
        db_layout.addWidget(self._db_info_label)

        b2 = PushButton("Обновить базу (полное сканирование)")
        b2.clicked.connect(lambda: start_operation("scan", True, "Обновление базы"))
        db_layout.addWidget(b2)

        b3 = PushButton("Оптимизация базы данных…")
        b3.clicked.connect(lambda: start_operation("optimize", None, "Оптимизация базы данных"))
        db_layout.addWidget(b3)

        b4 = PushButton("Сбросить результаты поиска дубликатов…")
        b4.setToolTip(
            "Удалить все сохранённые группы точных и похожих дубликатов из кэша "
            "базы данных. Поиск придётся запускать заново."
        )
        b4.clicked.connect(lambda: start_operation("reset_duplicates", None, "Сброс кэша дубликатов"))
        db_layout.addWidget(b4)

        cfg = scan_settings.load(self.settings)
        startup_cb = QCheckBox("Сканировать при запуске")
        startup_cb.setChecked(bool(cfg["scan/startup"]))
        db_layout.addWidget(startup_cb)
        delay_row = QHBoxLayout()
        delay_row.addWidget(QLabel("Задержка старта (с):"))
        delay_spin = QSpinBox()
        delay_spin.setRange(0, 3600)  # те же пределы, что в менеджере папок
        delay_spin.setValue(int(cfg["scan/startup_delay_s"]))
        delay_row.addWidget(delay_spin)
        db_layout.addLayout(delay_row)
        periodic_cb = QCheckBox("Периодическое сканирование")
        periodic_cb.setChecked(bool(cfg["scan/periodic"]))
        db_layout.addWidget(periodic_cb)
        interval_row = QHBoxLayout()
        interval_row.addWidget(QLabel("Интервал (мин):"))
        interval_spin = QSpinBox()
        interval_spin.setRange(1, 1440)  # те же пределы, что в менеджере папок
        interval_spin.setValue(int(cfg["scan/interval_min"]))
        interval_row.addWidget(interval_spin)
        db_layout.addLayout(interval_row)

        # Auto-optimize checkbox
        auto_opt_cb = QCheckBox("Автоматически оптимизировать базу каждые")
        auto_opt_cb.setChecked(bool(self.settings.value("db/auto_optimize", False)))
        db_layout.addWidget(auto_opt_cb)
        auto_opt_row = QHBoxLayout()
        auto_opt_row.addStretch(1)
        auto_opt_days = QSpinBox()
        auto_opt_days.setRange(1, 90)
        auto_opt_days.setValue(int(self.settings.value("db/auto_optimize_days", 7)))
        auto_opt_days.setSuffix(" дней")
        auto_opt_days.setEnabled(auto_opt_cb.isChecked())
        auto_opt_cb.toggled.connect(auto_opt_days.setEnabled)
        auto_opt_row.addWidget(auto_opt_days)
        db_layout.addLayout(auto_opt_row)

        db_layout.addWidget(QLabel("<b>Хеширование</b>"))
        self._hash_chk = QCheckBox("Фоновое хеширование")
        self._hash_chk.setChecked(self._hash_enabled())
        db_layout.addWidget(self._hash_chk)
        self._hash_rebuild_new_cb = QCheckBox("Только новые или изменённые")
        self._hash_rebuild_new_cb.setChecked(bool(self.settings.value("hash/rebuild_only_new", True)))
        db_layout.addWidget(self._hash_rebuild_new_cb)
        b4 = PushButton("Перехешировать всё")
        b4.clicked.connect(self._rehash_all)
        db_layout.addWidget(b4)
        db_layout.addStretch(1)
        tabs.addTab(tab_db, "База данных")

        # --- Кэш ---
        # Use scroll area for better UX
        cache_scroll = QScrollArea()
        cache_scroll.setWidgetResizable(True)
        cache_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cache_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        
        cache_content = QWidget()
        cache_layout = QVBoxLayout(cache_content)
        cache_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        cache_layout.setContentsMargins(12, 12, 12, 12)
        cache_layout.setSpacing(12)

        # Cache size info
        self._cache_info_label = QLabel()
        self._cache_info_label.setWordWrap(True)
        self._cache_info_label.setStyleSheet(f"color: {theme.current()['muted']}; font-size: 12px;")
        self._update_cache_info_label()
        cache_layout.addWidget(self._cache_info_label)

        # Cache type checkboxes
        cache_types_group = QWidget()
        cache_types_layout = QHBoxLayout(cache_types_group)
        cache_types_layout.setContentsMargins(0, 0, 0, 0)
        cache_types_layout.setSpacing(16)
        self._cache_video_cb = QCheckBox("Кэшировать превью видео")
        self._cache_video_cb.setChecked(bool(self.settings.value("cache/video", True)))
        cache_types_layout.addWidget(self._cache_video_cb)
        # Changed from "RAW" to "изображений" - applies to all image types
        # Migration: if old "cache/raw" exists, use its value for "cache/images"
        cache_images_val = self.settings.value("cache/images")
        if cache_images_val is None:
            # Migrate from old "cache/raw" setting
            cache_images_val = self.settings.value("cache/raw", True)
        self._cache_images_cb = QCheckBox("Кэшировать превью изображений")
        self._cache_images_cb.setChecked(bool(cache_images_val))
        cache_types_layout.addWidget(self._cache_images_cb)
        cache_types_layout.addStretch(1)
        cache_layout.addWidget(cache_types_group)

        # Clear cache button - styled as destructive, limited width
        clear_cache_btn = PushButton("Очистить кэш")
        clear_cache_btn.setToolTip("Удалить все файлы кэша миниатюр")
        clear_cache_btn.clicked.connect(self._clear_cache)
        clear_cache_btn.setFixedWidth(180)
        clear_cache_btn.setStyleSheet("""
            QPushButton {
                background-color: #d32f2f;
                color: white;
                border: none;
                border-radius: 4px;
                padding: 8px 16px;
                font-weight: 500;
            }
            QPushButton:hover {
                background-color: #b71c1c;
            }
            QPushButton:pressed {
                background-color: #c62828;
            }
        """)
        cache_layout.addWidget(clear_cache_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        # Cache mode radio buttons
        mode_group = QWidget()
        mode_layout = QVBoxLayout(mode_group)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        mode_layout.setSpacing(8)
        
        self._cache_rb_current = QRadioButton("Только текущая папка")
        self._cache_rb_custom = QRadioButton("Заданное количество")
        current_mode = str(self.settings.value("thumbs/cache_mode", "custom"))
        if current_mode not in ("current", "custom"):
            current_mode = "custom"
        if current_mode == "current":
            self._cache_rb_current.setChecked(True)
        else:
            self._cache_rb_custom.setChecked(True)
        mode_layout.addWidget(self._cache_rb_current)
        mode_layout.addWidget(self._cache_rb_custom)
        cache_layout.addWidget(mode_group)

        # Count spinbox - fixed width
        count_row = QHBoxLayout()
        count_row.setSpacing(8)
        count_label = QLabel("Количество:")
        count_label.setFixedWidth(100)
        count_row.addWidget(count_label)
        count_spin = QSpinBox()
        count_spin.setRange(10, 100000)
        count_spin.setValue(as_int(self.settings.value("thumbs/cache_count", 200), 200))
        count_spin.setFixedWidth(120)
        count_row.addWidget(count_spin)
        count_row.addStretch(1)
        cache_layout.addLayout(count_row)
        count_spin.setEnabled(self._cache_rb_custom.isChecked())
        self._cache_rb_custom.toggled.connect(lambda c: count_spin.setEnabled(c))

        # Prefetch spinbox - fixed width
        prefetch_row = QHBoxLayout()
        prefetch_row.setSpacing(8)
        prefetch_label = QLabel("Предзагрузка файлов:")
        prefetch_label.setFixedWidth(140)
        prefetch_row.addWidget(prefetch_label)
        prefetch_spin = QSpinBox()
        prefetch_spin.setRange(100, 100000)
        prefetch_spin.setValue(as_int(self.settings.value("view/prefetch_count", 2000), 2000))
        prefetch_spin.setFixedWidth(120)
        prefetch_row.addWidget(prefetch_spin)
        prefetch_row.addStretch(1)
        cache_layout.addLayout(prefetch_row)

        # RAM-бюджет единого кэша миниатюр (T4.5)
        ram_row = QHBoxLayout()
        ram_row.setSpacing(8)
        ram_label = QLabel("Бюджет миниатюр в RAM (МБ):")
        ram_label.setFixedWidth(200)
        ram_row.addWidget(ram_label)
        ram_spin = QSpinBox()
        ram_spin.setObjectName("thumbRamBudget")
        ram_spin.setRange(MIN_BUDGET_MB, MAX_BUDGET_MB)
        ram_spin.setValue(self._thumb_ram_budget())
        ram_spin.setFixedWidth(120)
        ram_row.addWidget(ram_spin)
        ram_row.addStretch(1)
        cache_layout.addLayout(ram_row)

        # Video preview percentage - fixed width
        video_pct_row = QHBoxLayout()
        video_pct_row.setSpacing(8)
        video_pct_label = QLabel("Превью видео (%):")
        video_pct_label.setFixedWidth(140)
        video_pct_row.addWidget(video_pct_label)
        video_pct_spin = QSpinBox()
        video_pct_spin.setRange(0, 100)
        video_pct_spin.setValue(as_int(self.settings.value("video/preview_pct", 10), 10))
        video_pct_spin.setFixedWidth(120)
        video_pct_row.addWidget(video_pct_spin)
        video_pct_row.addStretch(1)
        cache_layout.addLayout(video_pct_row)

        # Features cache max size (GB) - fixed width
        features_size_row = QHBoxLayout()
        features_size_row.setSpacing(8)
        features_size_label = QLabel("Макс. кэш признаков (ГБ):")
        features_size_label.setFixedWidth(180)
        features_size_row.addWidget(features_size_label)
        features_size_spin = QSpinBox()
        features_size_spin.setRange(1, 500)
        features_size_spin.setValue(
            as_int(self.settings.value("features/max_size_gb", 50), 50)
        )
        features_size_spin.setFixedWidth(120)
        features_size_row.addWidget(features_size_spin)
        features_size_row.addStretch(1)
        cache_layout.addLayout(features_size_row)

        # Regenerate video previews button - limited width
        regen_btn = PushButton("Обновить превью видео")
        regen_btn.setFixedWidth(220)
        regen_btn.clicked.connect(lambda: start_operation("regen_video", None, "Обновление превью видео"))
        cache_layout.addWidget(regen_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        # Add spacer at the bottom to push everything up
        cache_layout.addStretch(1)

        cache_scroll.setWidget(cache_content)
        
        # Store scrollbar reference for position persistence
        self._cache_scrollbar = cache_scroll.verticalScrollBar()
        self._restore_cache_scroll_position()
        self._cache_scrollbar.valueChanged.connect(self._save_cache_scroll_position)

        tabs.addTab(cache_scroll, "Кэш")

        layout.addWidget(tabs)
        btns = QHBoxLayout()
        ok = PushButton("OK")
        cancel = PushButton("Отмена")
        btns.addStretch(1)
        btns.addWidget(ok)
        btns.addWidget(cancel)
        layout.addLayout(btns)
        self._settings_ok_btn = ok
        ok.clicked.connect(dlg.accept)
        cancel.clicked.connect(dlg.reject)

        # Initial validation
        self._validate_data_dir(self._data_dir_edit.text())

        if dlg.exec() == QDialog.DialogCode.Accepted:
            # применить
            self.settings.setValue("ui/language", lang_combo.currentData())
            theme_key = "dark" if theme_combo.currentIndex() == 0 else "light"
            self.settings.setValue("theme", theme_key)
            self._set_theme(theme_key)
            ts_key = ("small", "medium", "large", "huge")[thumb_combo.currentIndex()]
            self.settings.setValue("thumb_size", ts_key)
            self._set_thumb_size(ts_key)
            srt_key = ("name", "date", "size")[sort_combo.currentIndex()]
            self.settings.setValue("sort", srt_key)
            self._sort = srt_key

            # Folder sort settings: ключ — из «Сортировки папок», направление —
            # из отдельного «Порядка для папок» (как в меню «Вид → Папки»)
            fs_key = ("name", "count", "size", "date")[
                max(0, min(3, folder_sort_combo.currentIndex()))
            ]
            fs_desc = folder_order_combo.currentIndex() == 1
            self.settings.setValue("folder_sort", fs_key)
            self.settings.setValue("folder_sort_dir", "desc" if fs_desc else "asc")
            self._folder_sort = fs_key
            self._folder_sort_desc = fs_desc
            for k, act in self._folder_sort_actions.items():
                act.setChecked(k == fs_key)
            self._folder_asc_act.setChecked(not fs_desc)
            self._folder_desc_act.setChecked(fs_desc)

            # File order
            file_desc = file_order_combo.currentIndex() == 1
            self.settings.setValue("sort_dir", "desc" if file_desc else "asc")
            self._sort_desc = file_desc
            self._sort_asc_act.setChecked(not file_desc)
            self._sort_desc_act.setChecked(file_desc)

            self._refresh_current_view()

            # scan settings
            self.settings.setValue("scan/startup", startup_cb.isChecked())
            self.settings.setValue("scan/startup_delay_s", delay_spin.value())
            self.settings.setValue("scan/periodic", periodic_cb.isChecked())
            self.settings.setValue("scan/interval_min", interval_spin.value())
            self._apply_scan_settings()
            if self._hash_chk.isChecked() != self._hash_enabled():
                self._on_hash_toggled(self._hash_chk.isChecked())
            self.settings.setValue("hash/rebuild_only_new", self._hash_rebuild_new_cb.isChecked())

            # database auto-optimize
            self.settings.setValue("db/auto_optimize", auto_opt_cb.isChecked())
            self.settings.setValue("db/auto_optimize_days", auto_opt_days.value())

            # cache
            if self._cache_rb_current.isChecked():
                mode = "current"
            else:
                mode = "custom"
            self.settings.setValue("thumbs/cache_mode", mode)
            self.settings.setValue("thumbs/cache_count", count_spin.value())
            self.settings.setValue("view/prefetch_count", prefetch_spin.value())
            self.settings.setValue("thumbs/ram_budget_mb", ram_spin.value())
            self.model.thumb_cache.set_budget(ram_spin.value())
            self._update_cache_info_label()
            self.settings.setValue("video/preview_pct", video_pct_spin.value())
            self.settings.setValue("cache/video", self._cache_video_cb.isChecked())
            self.settings.setValue("cache/images", self._cache_images_cb.isChecked())
            self.settings.setValue("features/max_size_gb", features_size_spin.value())

            # типы файлов: применяем локальную копию только при OK
            if hasattr(self, "_ft_enabled_temp"):
                enabled = sorted(self._ft_enabled_temp)
                self.settings.setValue("file_types/enabled", ",".join(enabled))
                # без этого is_supported() продолжает использовать старый
                # ALLOWED_EXTS и изменения типов не применяются до рестарта
                from app import imaging
                imaging.set_allowed_exts(enabled)
                self._refresh_current_view()
            new_data_dir = self._data_dir_edit.text().strip()
            if new_data_dir and new_data_dir != str(self.settings.value("data_dir", "")):
                self.settings.setValue("data_dir", new_data_dir)
                QMessageBox.information(self, "Папка данных", "Перезапустите приложение для применения.")
            self.settings.sync()
            self.model.thumb_cache_limit = self._thumb_cache_limit()
            self.model._page_size = as_int(self.settings.value("view/prefetch_count", 2000), 2000)

    def _validate_data_dir(self, text: str):
        """Validate the data directory path."""
        path = Path(text.strip()) if text.strip() else None
        valid = True
        error_msg = ""
        if path:
            if not path.exists():
                valid = False
                error_msg = "Папка не существует"
            elif not path.is_dir():
                valid = False
                error_msg = "Указанный путь не является папкой"
            elif not os.access(path, os.W_OK):
                valid = False
                error_msg = "Нет прав на запись в эту папку"
        else:
            valid = False
            error_msg = "Путь не может быть пустым"

        # Visual feedback
        if valid:
            self._data_dir_edit.setStyleSheet("")
            self._data_dir_edit.setToolTip("Папка для хранения базы данных и кэша миниатюр")
        else:
            self._data_dir_edit.setStyleSheet("border: 2px solid #ff4444;")
            self._data_dir_edit.setToolTip(error_msg)

        # Enable/disable OK button
        if self._settings_ok_btn:
            self._settings_ok_btn.setEnabled(valid)

    def _update_db_info_label(self):
        """Update the database info label with current stats."""
        try:
            db_path = Path(self.catalog.db_path)
            sim_path = Path(self.catalog.similarity_path)
            size_mb = db_path.stat().st_size / (1024 * 1024) if db_path.exists() else 0
            sim_mb = sim_path.stat().st_size / (1024 * 1024) if sim_path.exists() else 0
            photo_count = self.catalog.total_photos()
            folder_count = len(self.catalog.get_folders())
            self._db_info_label.setText(
                f"Библиотека: {size_mb:.1f} МБ  |  Кеш: {sim_mb:.1f} МБ  |  "
                f"Фотографий: {photo_count:,}  |  Папок в БД: {folder_count:,}"
            )
        except Exception:
            self._db_info_label.setText("Информация о БД недоступна")

    def _update_cache_info_label(self):
        """Update the cache info label with current cache size."""
        try:
            thumbs_path = Path(self.thumbs_dir)
            if thumbs_path.exists():
                total_size = sum(f.stat().st_size for f in thumbs_path.rglob("*") if f.is_file())
                size_gb = total_size / (1024 ** 3)
                size_mb = total_size / (1024 ** 2)
                if size_gb >= 1:
                    size_str = f"{size_gb:.2f} ГБ"
                else:
                    size_str = f"{size_mb:.1f} МБ"
                ram_mb = self.model.thumb_cache.budget_bytes // (1024 * 1024)
                self._cache_info_label.setText(
                    f"Текущий размер кэша: {size_str}  ·  в RAM: {ram_mb} МБ"
                )
            else:
                self._cache_info_label.setText("Кэш не создан")
        except Exception:
            self._cache_info_label.setText("Информация о кэше недоступна")

    def _restore_cache_scroll_position(self):
        """Restore the scroll position of the cache tab."""
        if hasattr(self, '_cache_scrollbar') and self._cache_scrollbar:
            pos = self.settings.value("cache/scroll_position", 0)
            try:
                self._cache_scrollbar.setValue(int(pos))
            except Exception:
                pass

    def _save_cache_scroll_position(self, value: int):
        """Save the scroll position of the cache tab."""
        self.settings.setValue("cache/scroll_position", value)

    def _run_with_progress(self, operation: str, param=None, title: str = ""):
        """Запустить операцию в фоне и показывать её в очереди задач.

        Раньше здесь был WindowModal QProgressDialog: поток был фоновым, но
        всё окно блокировалось, и нельзя было продолжить работу с библиотекой.
        Теперь прогресс, отмена и статус идут через общую панель задач.
        """
        from PySide6.QtCore import QThread

        if operation == "regen_video" and not self._confirm_regen_video_previews():
            return
        running = getattr(self, "_op_thread", None)
        if running is not None and running.isRunning():
            self.statusBar().showMessage("Другая операция уже выполняется", 5000)
            return

        task_key = "scan" if operation == "scan" else f"op_{operation}"
        self._task_queue.add_task(
            task_key, title, "", cancellable=True, priority=TaskPriority.HIGH
        )

        class _OpThread(QThread):
            progress = Signal(int, int, str)
            finished_ok = Signal()
            finished_err = Signal(str)
            finished_cancelled = Signal()
            stage = Signal(str)  # "fts" — дальше операция не прерывается
            scanRootRequested = Signal(str, bool)  # старт скана — только в GUI-потоке

            def __init__(self, win, op, param):
                super().__init__()
                self.win = win
                self.op = op
                self.param = param
                self.done_total = 0
                self.result = None  # результат операций с возвратом данных
                self._cancel = threading.Event()

            def cancel(self):
                self._cancel.set()

            def is_cancelled(self) -> bool:
                return self._cancel.is_set()

            def run(self):
                try:
                    if self.op == "scan":
                        roots = self.win.catalog.list_roots()
                        total_roots = len(roots)
                        for i, root in enumerate(roots):
                            if self.is_cancelled():
                                break
                            root_path = root["path"]
                            # скан запускает главный поток: _scan_root трогает
                            # виджеты и очередь задач, из этого потока нельзя
                            self.scanRootRequested.emit(root_path, self.param)
                            deadline = time.monotonic() + 10.0
                            while (
                                root_path not in self.win._scanning_roots
                                and not self.is_cancelled()
                                and time.monotonic() < deadline
                            ):
                                self.msleep(20)
                            if self.is_cancelled():
                                self._cancel_scan(root_path)
                                break
                            while (
                                root_path in self.win._scanning_roots
                                and not self.is_cancelled()
                            ):
                                self.msleep(100)
                            if self.is_cancelled():
                                self._cancel_scan(root_path)
                                break
                            self.progress.emit(i + 1, total_roots, f"Готово: {root_path}")
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                    elif self.op == "optimize":
                        if not self.win.catalog.optimize(
                            cancel=self.is_cancelled, on_stage=self.stage.emit
                        ):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Оптимизация завершена")
                    elif self.op == "reset_duplicates":
                        if not self.win.catalog.clear_duplicate_cache(cancel=self.is_cancelled):
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Кэш очищен")
                    elif self.op == "cleanup_empty":
                        from app.fsutil import remove_empty_dirs

                        self.result = remove_empty_dirs(
                            self.param,
                            cancel=self.is_cancelled,
                            progress=lambda done, total, msg: self.progress.emit(done, total, msg),
                        )
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Готово")
                    elif self.op == "regen_video":
                        # работа идёт здесь же, в этом потоке: раньше метод
                        # запускал ещё один поток и крутил вечный while
                        total = len(self.win.catalog.video_photo_paths())
                        self.done_total = self.win._regen_video_previews(
                            lambda done, total=total: self.progress.emit(
                                done, total, f"Обработано: {done} из {total}"
                            ),
                            cancel=self.is_cancelled,
                        )
                        if self.is_cancelled():
                            self.finished_cancelled.emit()
                            return
                        self.progress.emit(1, 1, "Готово")
                    self.finished_ok.emit()
                except Exception as exc:
                    self.finished_err.emit(str(exc))

            def _cancel_scan(self, root: str):
                """Отменить конкретный скан и дождаться его реальной остановки."""
                # сигнал запуска мог ещё не дойти до GUI-потока: если поставить
                # отмену раньше, _scan в начале работы сбросит её
                appear_deadline = time.monotonic() + 2.0
                while (
                    root not in self.win._scanning_roots
                    and time.monotonic() < appear_deadline
                ):
                    self.msleep(20)
                self.win._worker.request_cancel(root)
                deadline = time.monotonic() + 15.0
                while root in self.win._scanning_roots and time.monotonic() < deadline:
                    self.msleep(50)

        t = _OpThread(self, operation, param)
        # держим ссылку: без неё Python соберёт QThread, пока он ещё работает
        self._op_thread = t
        t.scanRootRequested.connect(self._scan_root)
        t.finished.connect(
            lambda t=t: setattr(self, "_op_thread", None)
            if getattr(self, "_op_thread", None) is t
            else None
        )
        t.progress.connect(
            lambda done, total, msg: self._task_queue.update_task(task_key, done, total, msg)
        )

        def _finish_task(state: str, message: str):
            self._task_queue.set_status(task_key, state)
            self._task_queue.remove_task(task_key)
            self.statusBar().showMessage(message, 8000)

        # Пересборку FTS прерывать нельзя: убираем кнопку отмены в строке очереди
        t.stage.connect(
            lambda s: self._task_queue.add_task(task_key, title, cancellable=False)
            if s == "fts"
            else None
        )
        t.finished_ok.connect(lambda: _finish_task("completed", f"{title}: готово"))
        t.finished_cancelled.connect(lambda: _finish_task("cancelled", f"{title}: отменено"))
        if operation == "regen_video":
            # этот слот подключается последним: его итог важнее общего «готово»
            t.finished_ok.connect(lambda t=t: self._after_regen_video_previews(t.done_total))
            t.finished_cancelled.connect(
                lambda t=t: self._after_regen_video_previews(t.done_total, cancelled=True)
            )
        if operation == "cleanup_empty":
            # даже при отмене уже удалённые папки нужно убрать из каталога
            def _apply_cleanup(cancelled: bool = False):
                result = getattr(t, "result", None)
                if result:
                    self._on_cleanup_finished(result[0], result[1], show_report=not cancelled)

            t.finished_ok.connect(lambda: _apply_cleanup(False))
            t.finished_cancelled.connect(lambda: _apply_cleanup(True))

        def _on_operation_error(message: str):
            _finish_task("failed", f"{title}: ошибка")
            QMessageBox.critical(self, "Ошибка", message)

        t.finished_err.connect(_on_operation_error)
        t.start()

    def _clear_cache(self):
        reply = QMessageBox.question(
            self, "Очистить кэш",
            "Удалить все файлы кэша миниатюр? Они будут пересозданы при необходимости.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            thumbs_path = Path(self.thumbs_dir)
            if thumbs_path.exists():
                shutil.rmtree(thumbs_path)
                thumbs_path.mkdir(parents=True)
            self.catalog.clear_all_thumbs()
            self.model.thumb_cache.clear()
            self._update_cache_info_label()
            self._request_visible_thumbs()
            QMessageBox.information(self, "Готово", "Кэш очищен")
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка", f"Не удалось очистить кэш: {exc}")

    def _confirm_regen_video_previews(self) -> bool:
        answer = QMessageBox.question(
            self, "Обновить превью видео",
            "Пересчитать превью всех видео? Старые файлы будут удалены.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _regen_video_previews(self, on_progress, cancel=None) -> int:
        """Сбросить превью всех видео: удалить файлы и очистить thumb в БД.

        Выполняется в фоновом потоке (см. ``_run_with_progress``), поэтому
        здесь нет ни диалогов, ни доступа к виджетам — только колбэк прогресса
        и необязательная проверка отмены между пачками. Возвращает число
        обработанных видео (при отмене — меньшe общего).
        """
        items = self.catalog.video_photo_paths()
        total = len(items)
        done = 0
        for i in range(0, total, 500):
            if cancel is not None and cancel():
                break
            chunk = items[i:i + 500]
            paths = [p for p, _ in chunk]
            for _p, thumb in chunk:
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        logger.debug("не удалось удалить превью %s", thumb, exc_info=True)
            self.catalog.reset_video_thumbs(paths)
            done += len(chunk)
            on_progress(done, total)
        return done

    def _after_regen_video_previews(self, done: int, cancelled: bool = False):
        """UI-часть после фонового сброса: сбросить кэш миниатюр в памяти."""
        self.model.thumb_cache.clear()
        self._request_visible_thumbs()
        text = (
            f"Обновление превью отменено, обработано: {done} видео"
            if cancelled
            else f"Пересчитано превью: {done} видео"
        )
        self.statusBar().showMessage(text, 8000)

    def _thumb_ram_budget(self) -> int:
        """Бюджет RAM под кэш миниатюр (T4.5)."""
        return as_int(
            self.settings.value("thumbs/ram_budget_mb", 150), 150
        )

    def _thumb_cache_limit(self) -> int:
        mode = str(self.settings.value("thumbs/cache_mode", "custom"))
        if mode == "current":
            return 10**9
        return max(1, as_int(self.settings.value("thumbs/cache_count", 200), 200))

    def _on_dup_phase(self, text: str):
        self._dup_phase = text
        self._task_queue.add_task("duplicates", "Поиск дубликатов", priority=TaskPriority.NORMAL, pausable=True)
        self._task_queue.update_task("duplicates", 0, 0, text)

    def _on_dup_progress(self, done: int, total: int, _name: str):
        phase = self._dup_phase or "Поиск"
        self._task_queue.add_task("duplicates", "Поиск дубликатов", priority=TaskPriority.NORMAL, pausable=True)
        self._task_queue.update_task(
            "duplicates", done, total, f"{phase} · обработано: {done} из {total}"
        )

    def _open_duplicates(self):
        """Сервис → Поиск дубликатов: страница в главном окне (как в digiKam)."""
        from app.views.duplicates import DuplicatesPage

        if self._dup_page is None:
            page = DuplicatesPage(
                self.catalog,
                self.thumbs_dir,
                current_folder=self._current_folder,
                parent=self,
            )
            page.backRequested.connect(self._close_duplicates)
            page.folderRequested.connect(self._show_duplicates_folder)
            page.photosDeleted.connect(self._on_duplicates_deleted)
            self._dup_phase = ""
            page._new_ctrl.phaseChanged.connect(self._on_dup_phase)
            page._new_ctrl.progressChanged.connect(self._on_dup_progress)
            page._new_ctrl.finished.connect(lambda _c: self._task_queue.remove_task("duplicates"))
            page.searchingChanged.connect(lambda _s: self._refresh_hash_pause_state())
            self._dup_page = page
            self.pages.addWidget(page)
        if self.pages.currentWidget() is not self._dup_page:
            self._page_before_dup = self.pages.currentWidget()
        self.pages.setCurrentWidget(self._dup_page)

    def _close_duplicates(self):
        if self._dup_page is not None:
            self._dup_page._stop_search()
            from PySide6.QtCore import QCoreApplication
            QCoreApplication.processEvents()
        if self._page_before_dup is not None:
            self.pages.setCurrentWidget(self._page_before_dup)
        else:
            self.pages.setCurrentIndex(0)

    def _show_duplicates_folder(self, folder: str):
        """«Показать в библиотеке» из дубликатов: вернуться и открыть папку."""
        self._close_duplicates()
        if folder and os.path.isdir(folder):
            self._load_folder(folder, scan=False)

    def _on_duplicates_deleted(self, paths: list[str]):
        """После удаления дубликатов: убрать пустые папки и обновить ленту."""
        paths = [p for p in (paths or []) if p]
        for p in paths:
            self.catalog.remove_photo(p)
        roots = [r["path"] for r in self.catalog.list_roots()]
        sources = sorted({os.path.dirname(os.path.normpath(p)) for p in paths})
        removed, _failed = (
            remove_empty_parents(sources, roots) if sources and roots else ([], [])
        )
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after duplicates delete", exc_info=True)
        self._rebuild_tree()
        msg = f"В Корзину: {len(paths)}"
        if removed:
            msg += f", удалено пустых папок: {len(removed)}"
        if paths or removed:
            self.statusBar().showMessage(msg, 8000)
        # открытая папка могла исчезнуть — вернуться к обзору
        if self._current_folder and not os.path.isdir(self._current_folder):
            self._current_folder = None
        if self._current_folder:
            self._reload_current_folder()
        elif self._search_text.strip():
            self._on_search(self._search_text)
        elif self._current_tag or self._all_tags_view:
            self._on_tag_selected(self._current_tag)
        else:
            self._load_overview()

    def _tags_or_tag_manager(self):
        if self._current_tag:
            # Диалог тегов принимает список ПУТЕЙ фото. Раньше сюда
            # передавалось имя тега (строка), и TagsDialog разбивал её
            # на отдельные символы — в диалоге было «фото» по числу букв,
            # а по OK теги писались на мусорные пути.
            self._open_tags_dialog(self._selected_photo_paths() or self.model.paths())
        else:
            # иначе — менеджер тегов
            dlg = TagManagerDialog(self.catalog, self)
            dlg.exec()

    def _open_tags_dialog(self, paths):
        """Диалог тегов для одного или нескольких фото."""
        if isinstance(paths, str):
            paths = [paths]
        paths = [p for p in (paths or []) if p]
        if not paths:
            return
        dlg = TagsDialog(self.catalog, paths, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()
            self._refresh_tags()

    def _refresh_tags(self):
        """Перечитать список тегов (после назначения/удаления/скана)."""
        self.tag_panel.refresh()

    def _open_folder_manager(self):
        from app.views.folder_manager import FolderManagerDialog
        dlg = FolderManagerDialog(self.catalog, self)
        dlg.exec()
        self._rebuild_tree()

    def _show_about(self):
        QMessageBox.about(self, "О PhotoDesk", "PhotoDesk v5\nМенеджер фотографий с тегами, поиском дубликатов и редактированием.")

    def _on_orphan_thumbs_removed(self, count: int):
        self.statusBar().showMessage(f"Удалено сиротских миниатюр: {count}", 5000)

    def _enforce_thumb_cache_limit(self) -> int:
        """Удалить самые старые миниатюры, если кэш превышает лимит (LRU)."""
        thumbs = self.thumbs_dir
        if not os.path.isdir(thumbs):
            return 0
        max_mb = as_int(self.settings.value("thumbs/cache_max_mb", 500), 500)
        max_bytes = max_mb * 1024 * 1024
        used = {os.path.basename(t) for t in self.catalog.referenced_thumbs() if t}
        files = []
        total = 0
        try:
            for name in os.listdir(thumbs):
                fp = os.path.join(thumbs, name)
                if not os.path.isfile(fp):
                    continue
                st = os.stat(fp)
                files.append((fp, st.st_size, st.st_mtime, name in used))
                total += st.st_size
        except OSError:
            return 0
        if total <= max_bytes:
            self.statusBar().showMessage(f"Кэш миниатюр: {total // (1024*1024)} МБ (лимит {max_mb} МБ)", 5000)
            return 0
        # сортируем по mtime (старые первыми), не трогаем referenced
        files.sort(key=lambda x: x[2])
        removed = 0
        for fp, size, _mtime, is_used in files:
            if total <= max_bytes:
                break
            if is_used:
                continue
            try:
                os.remove(fp)
                total -= size
                removed += 1
            except OSError:
                continue
        self.statusBar().showMessage(f"Удалено {removed} файлов кэша. Осталось {total // (1024*1024)} МБ", 5000)
        return removed

    def _cleanup_orphan_thumbs(self) -> int:
        """Удалить файлы кэша миниатюр, на которые не ссылается база.

        Свежие файлы (моложе суток) не трогаем: они могут быть результатом
        генерации, ещё не записанной в каталог. Возвращает число удалённых.
        """
        thumbs = self.thumbs_dir
        if not os.path.isdir(thumbs):
            return 0
        used = {
            os.path.basename(t)
            for t in self.catalog.referenced_thumbs()
            if t
        }
        cutoff = time.time() - 24 * 3600
        removed = 0
        try:
            names = os.listdir(thumbs)
        except OSError:
            return 0
        for name in names:
            if name in used:
                continue
            fp = os.path.join(thumbs, name)
            try:
                if not os.path.isfile(fp) or os.path.getmtime(fp) >= cutoff:
                    continue
                os.remove(fp)
                removed += 1
            except OSError:
                continue
        return removed

    def _cleanup_orphan_thumbs_background(self):
        # фоновая уборка сиротских превью
        def run():
            try:
                removed = self._cleanup_orphan_thumbs()
            except Exception:
                logger.debug("orphan thumbs cleanup failed", exc_info=True)
                return
            try:
                self.orphanThumbsRemoved.emit(removed)
            except RuntimeError:
                # окно уже закрыто — сообщать некому
                pass

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()

    def _cleanup_features_background(self):
        """Ограничить кэш ORB-признаков по размеру и возрасту."""
        from app.features import prune_feature_cache

        max_gb = as_int(self.settings.value("features/max_size_gb", 50), 50)

        def run():
            try:
                prune_feature_cache(self.catalog.features_dir, max_bytes=max_gb * 1024 ** 3)
            except Exception:
                logger.debug("feature cache cleanup failed", exc_info=True)

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()

    def _vacuum_after_migration(self):
        """Освободить место в catalog.db после переноса таблиц кеша."""
        def run():
            if self._closing:
                return
            try:
                logger.info("VACUUM после миграции кеша в similarity.db…")
                self.catalog.optimize(cancel=lambda: self._closing)
                logger.info("VACUUM после миграции завершён")
            except Exception:
                logger.exception("VACUUM после миграции не удался")

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()

    def _ft_apply_enabled_temp(self):
        # сборка временного набора
        self._ft_enabled_temp = {ext for ext, cb in self._ft_checks.items() if cb.isChecked()}

    def _ft_on_toggle_group(self, checks: list[QCheckBox], btn: PushButton):
        any_unchecked = any(not cb.isChecked() for cb in checks)
        for cb in checks:
            cb.setChecked(any_unchecked)
        btn.setText("Снять выделение" if any_unchecked else "Выделить всё")

    def _ft_update_toggle_text(self, checks: list[QCheckBox], btn: PushButton):
        all_checked = all(cb.isChecked() for cb in checks)
        btn.setText("Снять выделение" if all_checked else "Выделить всё")

    def _refresh_hash_pause_state(self):
        if self._dup_page is not None and self._dup_page.searching:
            if self._hash_svc.running:
                self._hash_svc.pause()
        else:
            if self._hash_svc.paused:
                self._hash_svc.resume()

    def _on_files_dropped(self, paths: list[str], target: str | None = None):
        """Drop на дерево: папки добавляются корнями, файлы переносятся в папку.

        ``target`` — папка, на которую бросили файлы; после переноса опустевшие
        папки-источники и их пустые предки удаляются, каталог синхронизируется.
        """
        # Папки добавляются корнями НЕЗАВИСИМО от цели drop. Раньше это
        # работало только когда дерево пусто: _folder_at() подменял пустую
        # цель на currentItem(), и каталоги молча игнорировались.
        for p in paths:
            if os.path.isdir(p):
                self._add_root(p)
        files = [p for p in paths if not os.path.isdir(p)]
        if not files:
            return
        if target is None:
            return
        paths = files

        target = os.path.normpath(target)
        if not os.path.isdir(target):
            return
        moves: list[tuple[str, str]] = []
        sources: set[str] = set()
        failed = 0
        for src in paths:
            sp = Path(src)
            if not sp.is_file():
                continue
            if os.path.normpath(str(sp.parent)) == target:
                continue
            dest = Path(target) / sp.name
            if dest.exists():
                stem, suffix = sp.stem, sp.suffix
                n = 2
                while dest.exists():
                    dest = Path(target) / f"{stem} ({n}){suffix}"
                    n += 1
            try:
                shutil.move(str(sp), str(dest))
            except OSError:
                failed += 1
                continue
            moves.append((str(sp), str(dest)))
            sources.add(os.path.normpath(str(sp.parent)))

        if failed:
            QMessageBox.warning(self, "Перемещение", f"Не удалось переместить: {failed}")
        if not moves:
            return

        if not self._commit_file_moves(moves):
            self._rebuild_tree()
            return

        # опустевшие папки-источники + пустые предки (в пределах корней)
        roots = [r["path"] for r in self.catalog.list_roots()]
        removed, _failed_dirs = remove_empty_parents(sorted(sources), roots)
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after drop-move", exc_info=True)
            if self._current_folder and not os.path.isdir(self._current_folder):
                self._current_folder = None
        self._rebuild_tree()

        status = f"Перемещено в «{os.path.basename(target) or target}»: {len(moves)}"
        if removed:
            status += f", удалено пустых папок: {len(removed)}"
        self.statusBar().showMessage(status, 8000)

        if self._current_folder:
            self._reload_current_folder()
        else:
            self._load_overview()

    def _on_folder_context_menu(self, pos, path: str):
        """Show context menu for folder in tree."""
        menu = ContextMenuFactory.create_folder_tree_menu(
            self,
            path,
            on_scan=lambda: self._scan_root(path, full=True),
            on_remove=lambda: self._remove_root(path),
            on_rename=lambda: self._rename_folder(path),
            on_delete=lambda: self._delete_folder(path),
        )
        _safe_exec(menu, pos)

    def _rename_photo(self, path: str):
        """Переименовать фото: файл + запись каталога, с откатом при ошибке БД."""
        if not path or not os.path.isfile(path):
            return
        from PySide6.QtWidgets import QInputDialog

        old = os.path.abspath(path)
        name, ok = QInputDialog.getText(
            self, "Переименовать фото", "Новое имя файла:", text=os.path.basename(old)
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.sep in name or (os.altsep and os.altsep in name):
            QMessageBox.warning(self, "Переименовать", "Имя не должно содержать разделитель пути.")
            return
        new = os.path.join(os.path.dirname(old), name)
        if new == old:
            return
        if os.path.exists(new):
            QMessageBox.warning(self, "Переименовать", "Файл с таким именем уже существует.")
            return
        try:
            os.rename(old, new)
        except OSError as exc:
            QMessageBox.warning(self, "Переименовать", f"Не удалось переименовать файл: {exc}")
            return
        try:
            self.catalog.move_photos([(old, new)])
        except Exception as exc:
            try:
                os.rename(new, old)  # вернуть файл на место
            except OSError:
                logger.warning("rename rollback failed: %s", new, exc_info=True)
            QMessageBox.warning(self, "Переименовать", f"Не удалось обновить каталог: {exc}")
            return
        st = os.stat(new)
        self.catalog.upsert_photos([{
            "path": new,
            "folder": os.path.dirname(new),
            "name": name,
            "size": int(st.st_size),
            "mtime": int(st.st_mtime),
        }])
        self._refresh_current_view()
        self.statusBar().showMessage(f"Переименовано: {name}", 5000)

    def _rename_folder(self, path: str):
        """Переименовать папку: диск + все пути в каталоге."""
        if not path or not os.path.isdir(path):
            return
        from PySide6.QtWidgets import QInputDialog

        old = os.path.abspath(path)
        name, ok = QInputDialog.getText(
            self, "Переименовать папку", "Новое имя папки:", text=os.path.basename(old)
        )
        if not ok or not name.strip():
            return
        name = name.strip()
        if os.sep in name or (os.altsep and os.altsep in name):
            QMessageBox.warning(self, "Переименовать", "Имя не должно содержать разделитель пути.")
            return
        new = os.path.join(os.path.dirname(old), name)
        if new == old:
            return
        if os.path.exists(new):
            QMessageBox.warning(self, "Переименовать", "Папка с таким именем уже существует.")
            return
        try:
            os.rename(old, new)
        except OSError as exc:
            QMessageBox.warning(self, "Переименовать", f"Не удалось переименовать папку: {exc}")
            return
        try:
            self.catalog.rename_folder(old, new)
        except Exception as exc:
            try:
                os.rename(new, old)
            except OSError:
                logger.warning("folder rename rollback failed: %s", new, exc_info=True)
            QMessageBox.warning(self, "Переименовать", f"Не удалось обновить каталог: {exc}")
            return
        if self._current_folder and _is_under(self._current_folder, old):
            self._current_folder = new + self._current_folder[len(old):]
        self._rebuild_tree()
        self._refresh_current_view()
        self.statusBar().showMessage(f"Папка переименована: {name}", 5000)

    def _delete_folder(self, path: str):
        """Удалить папку с содержимым в корзину и убрать её из каталога."""
        if not path or not os.path.isdir(path):
            return
        reply = QMessageBox.question(
            self, "Удалить папку",
            f"Удалить папку «{os.path.basename(path)}» и её содержимое в Корзину?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from app.fsutil import move_to_recycle_bin

        succeeded, failed = move_to_recycle_bin([path])
        if not succeeded:
            QMessageBox.warning(self, "Удалить", "Не удалось удалить папку.")
            return
        self.catalog.delete_root_content(path)
        self.catalog.remove_root(path)
        if self._current_folder and _is_under(self._current_folder, path):
            self._current_folder = None
        self._rebuild_tree()
        if self._current_folder:
            self._reload_current_folder()
        else:
            self._load_overview()
        msg = f"Удалено в Корзину: {os.path.basename(path)}"
        if failed:
            msg += f" (не удалось: {len(failed)})"
        self.statusBar().showMessage(msg, 8000)

    def _remove_root(self, path: str):
        """Remove a root folder from tracking."""
        reply = QMessageBox.question(
            self, "Удалить папку",
            f"Удалить папку '{os.path.basename(path)}' из отслеживаемых?\nФайлы на диске не будут затронуты.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.catalog.remove_root(path)
            self._rebuild_tree()