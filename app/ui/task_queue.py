"""Панель очереди задач PhotoDesk.

Вынесена из ``MainWindow`` на этапе 1 архитектурного рефакторинга.
Имена классов, сигналы и поведение сохранены без изменений; ``MainWindow``
реэкспортирует ``TaskPriority`` и ``_TaskQueuePanel`` для совместимости.
"""

from __future__ import annotations

import threading
from enum import IntEnum

from app import theme
from app.i18n import t
from app.qt_limits import clamp_int32
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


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
        self.pause_btn.setToolTip(t('ui_5a7e0df76143', "Приостановить задачу"))
        self.pause_btn.setMinimumSize(26, 26)
        self.pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_btn.clicked.connect(self._on_pause_clicked)
        self.pause_btn.setVisible(pausable)
        top.addWidget(self.pause_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        
        self.cancel = QToolButton()
        self.cancel.setText("✕")
        self.cancel.setToolTip(t('ui_00c459c4d1b5', "Отменить задачу"))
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
            self.pause_btn.setToolTip(t('ui_6de44832a91a', "Возобновить задачу"))
        else:
            self.spinner.setVisible(True)
            self.spinner.start()
            self.cancel.setVisible(self.cancellable)
            self.pause_btn.setVisible(self.pausable)
            self._paused = False
            self.pause_btn.setText("⏸")
            self.pause_btn.setToolTip(t('ui_5a7e0df76143', "Приостановить задачу"))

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
        # RLock: обработчик taskPauseRequested может синхронно вернуться
        # в set_status/_resume_paused_tasks и повторно взять блокировку.
        self._pause_lock = threading.RLock()
        # Множество вместо bool: несколько HIGH-задач могут идти одновременно,
        # и завершение одной не должно «размораживать» остальные задачи.
        self._running_high: set[str] = set()
        # Какие задачи приостановлены именно арбитром (не пользователем).
        self._auto_paused: set[str] = set()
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
        self._title = QLabel(t('ui_a8a991a2f003', "Очередь задач"))
        self._title.setStyleSheet("font-weight: 600;")
        self._header.addWidget(self._title, 0, Qt.AlignmentFlag.AlignVCenter)
        self._count = QLabel("")
        self._header.addWidget(self._count, 0, Qt.AlignmentFlag.AlignVCenter)
        self._header.addStretch(1)
        self._toggle = QToolButton()
        self._toggle.setText("▾")
        self._toggle.setToolTip(t('ui_b7e92b1a6f7c', "Свернуть очередь задач"))
        self._toggle.setMinimumSize(26, 26)
        self._toggle.clicked.connect(self._on_toggle)
        self._header.addWidget(self._toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        # Close button
        self._close_btn = QToolButton()
        self._close_btn.setText("✕")
        self._close_btn.setToolTip(t('ui_7d8d189be440', "Закрыть очередь задач"))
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
        # Без прокрутки 10+ задач делали панель выше окна: верхние строки
        # уходили за экран, и отменить их было невозможно.
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(False)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setWidget(self._container)
        self._root.addWidget(self._scroll)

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
        full_body_h = 0
        if self._expanded and self._tasks:
            rows = list(self._tasks.values())
            full_body_h = sum(r.height() for r in rows) + self._layout.spacing() * (len(rows) - 1)
        # Не выше половины родителя: иначе панель уходит за верх окна.
        visible_h = full_body_h
        parent = self.parent()
        if parent is not None:
            visible_h = min(visible_h, max(120, int(parent.height() * 0.5)))
        self._scroll.setVisible(bool(visible_h))
        if visible_h:
            # widgetResizable=False: контейнеру надо явно задать размер,
            # иначе строки получают нулевую ширину и накладываются друг на друга.
            self._container.setFixedHeight(full_body_h)
            self._scroll.setFixedHeight(visible_h)
            self.sync_scroll_width()
        else:
            self._scroll.setFixedHeight(0)
        height = margins.top() + margins.bottom() + header_h
        if visible_h:
            height += self._root.spacing() + visible_h
        self.setFixedHeight(height)
        # Видимость вертикального скроллбара меняет ширину вьюпорта, но
        # определяется только после activate/layout — корректируем следом.
        QTimer.singleShot(0, self.sync_scroll_width)
        self._notify_position()

    def _notify_position(self):
        parent = self.parent()
        callback = getattr(parent, "_position_task_queue", None)
        if callable(callback):
            callback()

    def isExpanded(self) -> bool:
        return self._expanded

    @property
    def _currently_running_high_priority(self) -> bool:
        """Совместимость: идёт ли хотя бы одна HIGH-задача."""
        return bool(self._running_high)

    def sync_scroll_width(self):
        """Подогнать ширину строк под видимую область прокрутки.

        Раньше бралась ширина панели минус 8 px, но у панели есть рамка
        (2 px), отступы layout (20 px) и вертикальный скроллбар (≈15 px).
        Контейнер получался шире вьюпорта, и проценты справа обрезались.
        """
        try:
            if not self._scroll.isVisible():
                return
            width = self._scroll.viewport().width()
            if width <= 0:  # layout ещё не активирован — считаем по геометрии
                m = self._root.contentsMargins()
                width = (self.width() - 2 * self.frameWidth()
                         - m.left() - m.right() - 2 * self._scroll.frameWidth())
            self._container.setFixedWidth(max(1, width))
        except RuntimeError:
            # виджет мог быть удалён к моменту срабатывания отложенного таймера
            return

    def collapsedWidth(self) -> int:
        """Natural width of the collapsed header: title, count and two buttons.

        Раньше заголовок не учитывался (считались только счётчик и кнопки),
        поэтому панель сжималась до ~120 px и текст «Очередь задач» обрезался
        до «Оче…». Учитываем фактическую ширину заголовка и все 3 промежутка
        между 4 виджетами строки заголовка.
        """
        title_w = max(
            self._title.sizeHint().width(),
            self._title.fontMetrics().horizontalAdvance(self._title.text()),
        )
        widths = [
            title_w,
            self._count.sizeHint().width(),
            self._toggle.sizeHint().width(),
            self._close_btn.sizeHint().width(),
        ]
        margins = self._root.contentsMargins()
        spacing = self._header.spacing() * 3
        return int(
            sum(widths) + margins.left() + margins.right()
            + spacing + self.frameWidth() * 2 + 8
        )

    def _on_toggle(self):
        self._expanded = not self._expanded
        self._toggle.setText("▾" if self._expanded else "▸")
        self._toggle.setToolTip(
            "Свернуть очередь задач" if self._expanded else "Развернуть очередь задач"
        )
        self._scroll.setVisible(self._expanded and bool(self._tasks))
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

        if priority >= TaskPriority.HIGH:
            was_empty = not self._running_high
            self._running_high.add(key)
            if was_empty:
                # Первая HIGH-задача замораживает задачи помельче.
                self._pause_lower_priority_tasks()
        elif self._currently_running_high_priority:
            # Раньше строка просто помечалась paused, а сигнал бэкенду не
            # уходил: поиск дубликатов продолжал работать «под видом ожидания».
            row.set_status("paused")
            self._auto_paused.add(key)
            self.taskPauseRequested.emit(key)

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
        self._running_high.discard(key)
        self._auto_paused.discard(key)

        self._update_count()

        # Разморозить ожидающие задачи можно только когда не осталось ни одной
        # HIGH-задачи (счётчик, а не «любая строка с приоритетом HIGH»).
        if was_high_priority and not self._running_high:
            self._resume_paused_tasks()
        
        # Auto-hide when no tasks left
        if not self._tasks and self._auto_hide:
            self.hide()
        self._fit()

    def _resume_paused_tasks(self):
        """Возобновить задачи, приостановленные арбитром (но не пользователем)."""
        with self._pause_lock:
            for key in list(self._auto_paused):
                row = self._tasks.get(key)
                if row is None:
                    self._auto_paused.discard(key)
                    continue
                if row.is_paused() and self._task_pausable.get(key, False):
                    row.set_status("running")
                    self.taskPauseRequested.emit(key)
                self._auto_paused.discard(key)

    def set_status(self, key: str, state: str):
        row = self._tasks.get(key)
        if row is None:
            return
        was_paused = row.is_paused()
        row.set_status(state)
        if state in ("completed", "cancelled", "failed"):
            # пустая панель не должна висеть в правом нижнем углу
            QTimer.singleShot(1200, lambda k=key, r=row: self._remove_if_same(k, r))
        priority = self._task_priorities.get(key, TaskPriority.NORMAL)

        if priority >= TaskPriority.HIGH:
            was_empty = not self._running_high
            if state == "running":
                self._running_high.add(key)
                if was_empty:
                    self._pause_lower_priority_tasks()
            elif state in ("completed", "cancelled", "failed", "paused"):
                self._running_high.discard(key)
                if not self._running_high:
                    self._resume_paused_tasks()
        else:
            if state in ("completed", "cancelled", "failed"):
                self._auto_paused.discard(key)
            elif (state == "running" and self._currently_running_high_priority
                  and self._task_pausable.get(key, False)):
                # Бэкенд сообщил «running», пока идёт HIGH-задача: вернуть
                # строку в ожидание. Не шлём повторный pause, если она уже
                # была приостановлена — иначе бэкенд начнёт переключаться.
                row.set_status("paused")
                if not was_paused:
                    self._auto_paused.add(key)
                    self.taskPauseRequested.emit(key)

    def _pause_lower_priority_tasks(self):
        """Приостановить все приостанавливаемые задачи ниже HIGH."""
        with self._pause_lock:
            for key, row in self._tasks.items():
                priority = self._task_priorities.get(key, TaskPriority.NORMAL)
                if (priority < TaskPriority.HIGH and self._task_pausable.get(key, False)
                        and not row.is_paused()):
                    row.set_status("paused")
                    self._auto_paused.add(key)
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
            # Возобновление вручную снимает задачу с авто-возобновления.
            self._auto_paused.discard(key)
            self.taskPauseRequested.emit(key)

    def _on_cancel(self, key: str):
        self.taskCancelled.emit(key)

    def _remove_if_same(self, key: str, row: _TaskRow):
        """Удалить завершённую строку, если за это время слот не переиспользован."""
        if self._tasks.get(key) is row:
            self.remove_task(key)

    def _update_count(self):
        n = len(self._tasks)
        self._count.setText(f"({n})" if n else "")
        if not n and self._auto_hide and not self._viewer_active:
            self.hide()

