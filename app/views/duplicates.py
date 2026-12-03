"""Страница «Поиск дубликатов» в главном окне: точные копии (SHA-256)
и похожие фото (dHash с поддержкой поворотов), по механизму digiKam.
"""

import html
import logging
import os
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import (
    QItemSelectionModel,
    QObject,
    QRunnable,
    QSize,
    Qt,
    QThread,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSlider,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import theme
from app.catalog import Catalog
from app.config import as_int, settings
from app.duplicate_search import (
    SIMILAR_PHASH_TOLERANCE,
    DuplicateSearchController,
    SearchConfig,
    semantic_threshold_from_similarity,
)
from app.duplicates_presenter import DuplicatesPresenter
from app.duplicates_util import plural_files as _plural_files
from app.duplicates_util import plural_folders as _plural_folders
from app.features import CV2_ERROR, HAVE_CV2
from app.fsutil import move_to_recycle_bin
from app.hashindex import (
    HashSnapshot,
)
from app.hashing import (
    DEFAULT_SIMILAR_THRESHOLD,
    SIMILAR_MAX_THRESHOLD,
    dhash_file,
    similarity_pct,
)
from app.i18n import t
from app.imaging import human_size, process_image
from app.models import ROW_PHOTO, PhotoListModel
from app.paths import is_under as _is_within
from app.ui.context_menus import ContextMenuFactory, _open_in_explorer, _safe_exec, ensure_selection_on_right_click
from app.views.photo_grid import PhotoGridView, thumb_size_px
from app.views.photo_view import PhotoGraphicsView
from app.views.tags import TagsDialog
from app.workers import thumb_dest_for

logger = logging.getLogger(__name__)

_ORIGINAL_QMENU_EXEC = QMenu.exec
_CACHE_BATCH = 200
HASH_WORKERS = 4            # потоки хеширования внутри поиска
INLINE_HASH_LIMIT = 3000    # столько нехешированных файлов поиск досчитает сам; больше — фон
_ROLE_PATH = int(Qt.ItemDataRole.UserRole)
_ROLE_SORT = int(Qt.ItemDataRole.UserRole) + 1  # ключ сортировки столбца


class _GroupsTree(QTreeWidget):
    """Дерево групп, принимающее дроп карточек (перегруппировка).

    Используется для вкладки «Похожие»: перетащенный на группу файл переносится
    в неё. Цель — корневая (top-level) группа под курсором.
    """

    photosRegrouped = Signal(list, list)  # (пути файлов, пути целевой группы)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        # сами элементы дерева не тянем — только принимаем дропы из ленты
        self.setDragDropMode(QTreeWidget.DragDropMode.DropOnly)

    def dragEnterEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            # acceptProposedAction обязателен, иначе Qt показывает
            # запрещающий курсор и dropEvent не вызывается
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):  # noqa: N802
        if not event.mimeData().hasUrls():
            event.ignore()
            return
        paths = [
            u.toLocalFile()
            for u in event.mimeData().urls()
            if u.isLocalFile() and u.toLocalFile()
        ]
        item = self.itemAt(event.position().toPoint())
        while item is not None and item.parent() is not None:
            item = item.parent()
        target = list(item.data(0, _ROLE_PATH) or []) if item is not None else []
        if not paths or not target:
            event.ignore()
            return
        event.acceptProposedAction()
        self.photosRegrouped.emit(paths, target)


class _GroupItem(QTreeWidgetItem):
    """Строка группы: сортировка по ключу из _ROLE_SORT, а не по тексту.

    По тексту «10» < «2» и «9 %» > «100 %»; здесь число файлов и процент
    сравниваются как числа, папка — без учёта регистра.
    """

    def __lt__(self, other):
        tree = self.treeWidget()
        col = tree.sortColumn() if tree is not None else 0
        a = self.data(col, _ROLE_SORT)
        b = other.data(col, _ROLE_SORT)
        if a is None or b is None:
            return super().__lt__(other)
        if a != b:
            return a < b
        # при равенстве — второй критерий, чтобы порядок был устойчивым
        alt = 1 if col == 2 else 2
        return self.data(alt, _ROLE_SORT) < other.data(alt, _ROLE_SORT)



class ImageCompareDialog(QDialog):
    """Модальное окно сравнения эталона и выбранного дубликата бок о бок."""

    def __init__(
        self, ref_path: str, dup_path: str, distance: int | None,
        parent=None, inliers: int | None = None, similarity: float | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle(t('ui_00b4759261db', "Визуальное сравнение изображений"))
        self.resize(1000, 650)
        self.setMinimumSize(800, 500)
        self.ref_path = ref_path
        self.dup_path = dup_path
        self.distance = distance
        self.inliers = inliers
        self.similarity = similarity
        self._build_ui()


    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._create_image_panel("Эталонное фото", self.ref_path))
        splitter.addWidget(self._create_image_panel("Выбранный дубликат", self.dup_path))
        splitter.setSizes([500, 500])
        root.addWidget(splitter, 1)

        info_panel = QFrame()
        info_panel.setFrameShape(QFrame.Shape.StyledPanel)
        info_l = QHBoxLayout(info_panel)
        info_l.setContentsMargins(10, 8, 10, 8)

        if self.similarity is not None or self.distance is not None or self.inliers:
            parts = []
            if self.similarity is not None:
                # то же число, что в списке групп и на карточке файла
                parts.append(f"<b>Сходство с эталоном:</b> {self.similarity:.1f} %")
            details = []
            if self.distance is not None:
                details.append(
                    f"dHash: {self.distance} бит "
                    f"({similarity_pct(self.distance):.1f} %, с учётом поворотов)"
                )
            if self.inliers:
                details.append(f"ключевых точек ORB + RANSAC: {self.inliers}")
            if details:
                parts.append("<b>Способы:</b> " + "  ".join(details))
            stats_text = "<br>".join(parts)
        else:
            stats_text = "<b>Точные дубликаты</b> (SHA-256 совпадает на 100%)"

        info_lbl = QLabel(stats_text)
        info_lbl.setTextFormat(Qt.TextFormat.RichText)
        info_l.addWidget(info_lbl)
        info_l.addStretch(1)

        btn_close = QPushButton(t('ui_4ae50d30739d', "Закрыть"))
        btn_close.clicked.connect(self.accept)
        info_l.addWidget(btn_close)
        root.addWidget(info_panel)

    def _create_image_panel(self, title: str, path: str) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(6)
        header = QLabel(f"<b>{title}</b>")
        header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(header)

        img_lbl = QLabel()
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img_lbl.setStyleSheet(f"background-color: {theme.current()['viewer_bg']}; border-radius: 4px;")
        # Декодировать сразу уменьшенную копию: QPixmap(path) читал бы
        # полное разрешение (десятки Мп) перед масштабированием и вешал UI.
        from PySide6.QtGui import QImageReader

        reader = QImageReader(path)
        reader.setAutoTransform(True)
        source = reader.size()
        if source.width() > 0 and source.height() > 0:
            scale = min(460 / source.width(), 460 / source.height(), 1.0)
            # setScaledSize(QSize(460, 460)) растягивал снимок в квадрат.
            reader.setScaledSize(
                QSize(max(1, int(source.width() * scale)), max(1, int(source.height() * scale)))
            )
        image = reader.read()
        if not image.isNull():
            pm = QPixmap.fromImage(image)
            img_lbl.setPixmap(pm)
            dim_str = f"{source.width()}×{source.height()}"
        else:
            img_lbl.setText(t('ui_1b382f7e3154', "Не удалось загрузить фото"))
            dim_str = "—"
        layout.addWidget(img_lbl, 1)

        try:
            size_str = human_size(os.path.getsize(path))
        except OSError:
            size_str = "—"

        meta_text = f"<b>Файл:</b> {os.path.basename(path)}<br><b>Размер:</b> {size_str}  <b>Разрешение:</b> {dim_str}"
        meta_lbl = QLabel(meta_text)
        meta_lbl.setTextFormat(Qt.TextFormat.RichText)
        meta_lbl.setWordWrap(True)
        layout.addWidget(meta_lbl)
        return w


class _InlineThumbSignals(QObject):
    ready = Signal(int, object, int)  # row, QImage, generation (значения безопасны между потоками)


class _InlineThumbTask(QRunnable):
    def __init__(self, signals: _InlineThumbSignals, row: int, path: str, generation: int):
        super().__init__()
        self._signals = signals
        self._row = row
        self._path = path
        self._generation = generation

    def run(self):
        try:
            from PySide6.QtCore import QSize, Qt
            from PySide6.QtGui import QImageReader

            reader = QImageReader(self._path)
            reader.setAutoTransform(True)
            # жёсткий setScaledSize(80x60) растягивал портретные фото в
            # ландшафт: масштабируем с сохранением пропорций
            box = QSize(80, 60)
            src = reader.size()
            if src.isValid() and src.width() > 0 and src.height() > 0:
                reader.setScaledSize(src.scaled(box, Qt.AspectRatioMode.KeepAspectRatio))
            image = reader.read()
            if not image.isNull():
                self._signals.ready.emit(self._row, image, self._generation)
        except Exception:
            logger.debug("inline thumb failed: %s", self._path, exc_info=True)


class _ComparePanel(QWidget):
    """Одна половина режима сравнения: фото, подпись и кнопка удаления."""

    deleteRequested = Signal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.path: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)
        is_reference = title.startswith("Эталон")
        header = QLabel(f"<b>{title}</b>")
        header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if is_reference:
            pal = theme.current()
            header.setStyleSheet(
                f"color: {pal['accent']}; border-bottom: 1px solid {pal['accent']}; "
                "padding-bottom: 3px;"
            )
        lay.addWidget(header)
        self.view = PhotoGraphicsView()
        lay.addWidget(self.view, 1)
        self.info = QLabel("—")
        self.info.setTextFormat(Qt.TextFormat.RichText)
        self.info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info.setWordWrap(False)  # имя всегда одна строка (усекается в _photo_info)
        lay.addWidget(self.info)
        self.delete_btn = QPushButton(t('ui_48f760992429', "Удалить это фото"))
        self.delete_btn.setObjectName("comparePhotoDeleteBtn")
        self.delete_btn.setFixedHeight(30)
        self.delete_btn.clicked.connect(self._on_delete)
        lay.addWidget(self.delete_btn)

    def set_path(self, path: str | None):
        self.path = path
        self.delete_btn.setEnabled(bool(path))

    def _on_delete(self):
        if self.path:
            self.deleteRequested.emit()


class InlineViewer(QWidget):
    """Просмотр фото на всю страницу «Поиск дубликатов».

    Навигация — кнопками ‹/› и лентой миниатюр, масштаб — колесом,
    двойной клик — «по размеру окна», назад — кнопкой."""

    closeRequested = Signal()
    prevPairRequested = Signal()
    nextPairRequested = Signal()
    deleteRequested = Signal(list)  # пути, отмеченные для удаления в сравнении

    def __init__(self, parent=None):
        super().__init__(parent)
        self._paths: list[str] = []
        self._pos = 0
        self._reference: str | None = None
        self._mode = "normal"
        self._similarity: float | None = None
        self._thumb_generation = 0
        self._thumb_signals = _InlineThumbSignals(self)
        self._thumb_signals.ready.connect(self._on_thumb_ready)
        self._thumb_pool = QThreadPool(self)
        self._thumb_pool.setMaxThreadCount(2)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        self._back = QPushButton(t('ui_da513cfc33a9', "← К списку дубликатов"))
        self._back.clicked.connect(self.closeRequested.emit)
        bar.addWidget(self._back)
        self._prev = QPushButton("‹")
        self._prev.setFixedWidth(36)
        self._prev.clicked.connect(lambda: self._step(-1))
        bar.addWidget(self._prev)
        self._next = QPushButton("›")
        self._next.setFixedWidth(36)
        self._next.clicked.connect(lambda: self._step(1))
        bar.addWidget(self._next)
        self._title = QLabel()
        self._title.setTextFormat(Qt.TextFormat.RichText)
        bar.addWidget(self._title, 1)

        # динамический выбор режима просмотра
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        for key, label in (("normal", "Обычный"), ("compare", "С эталоном")):
            btn = QPushButton(label)
            btn.setObjectName(f"viewMode_{key}")
            btn.setCheckable(True)
            btn.setChecked(key == self._mode)
            btn.clicked.connect(lambda _=False, k=key: self.set_view_mode(k))
            self._mode_group.addButton(btn)
            bar.addWidget(btn)

        lay.addLayout(bar)

        # карусель миниатюр, как в обычном просмотре фото: стрелки по бокам
        try:
            from app.views.photo_page import (
                ThumbStrip,
                _nav_button_style,
                _themed_arrow_icon,
            )

            self._strip = ThumbStrip()
            self._strip.photoChosen.connect(self._on_strip_chosen)
            # ThumbStrip имеет фиксированную высоту (88px) — не даём ему растягиваться по вертикали
            self._strip.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

            strip_container = QWidget()
            strip_l = QHBoxLayout(strip_container)
            strip_l.setContentsMargins(0, 0, 0, 0)
            strip_l.setSpacing(8)

            self._prev_pair = QPushButton()
            self._prev_pair.setObjectName("navBtn")
            self._prev_pair.setFixedSize(36, 72)
            self._prev_pair.setIconSize(QSize(18, 18))
            self._prev_pair.setToolTip(t('ui_bacd1a5cdeb1', "Предыдущая пара дубликатов"))
            self._prev_pair.clicked.connect(self.prevPairRequested.emit)
            strip_l.addWidget(self._prev_pair)

            strip_l.addWidget(self._strip, 1)

            self._next_pair = QPushButton()
            self._next_pair.setObjectName("navBtn")
            self._next_pair.setFixedSize(36, 72)
            self._next_pair.setIconSize(QSize(18, 18))
            self._next_pair.setToolTip(t('ui_84175fda067c', "Следующая пара дубликатов"))
            self._next_pair.clicked.connect(self.nextPairRequested.emit)
            strip_l.addWidget(self._next_pair)

            self._nav_button_style = _nav_button_style()
            self._themed_arrow_icon = _themed_arrow_icon
            for btn in (self._prev_pair, self._next_pair):
                btn.setStyleSheet(self._nav_button_style)
            self._prev_pair.setIcon(_themed_arrow_icon(left=True, muted=True))
            self._next_pair.setIcon(_themed_arrow_icon(left=False, muted=True))
            strip_container.setVisible(False)
            self._strip_container = strip_container
            lay.addWidget(strip_container)
        except Exception:
            self._strip = None
            self._strip_container = None
            self._prev_pair = None
            self._next_pair = None

        self._view = PhotoGraphicsView()
        lay.addWidget(self._view, 1)

        self._compare = QSplitter(Qt.Orientation.Horizontal)
        self._compare.setHandleWidth(6)
        self._compare.setStyleSheet(
            f"QSplitter::handle:horizontal {{ background: {theme.current()['btn_border']}; }}"
        )
        self._ref_panel = _ComparePanel("Эталонное фото")
        self._dup_panel = _ComparePanel("Выбранный дубликат")
        self._ref_panel.deleteRequested.connect(
            lambda: self._panel_delete_requested(self._ref_panel)
        )
        self._dup_panel.deleteRequested.connect(
            lambda: self._panel_delete_requested(self._dup_panel)
        )
        self._compare.addWidget(self._ref_panel)
        self._compare.addWidget(self._dup_panel)
        self._compare.setSizes([500, 500])
        self._compare.setVisible(False)
        lay.addWidget(self._compare, 1)

    def set_view_mode(self, mode: str):
        if mode not in ("normal", "compare"):
            return
        self._mode = mode
        for btn in self._mode_group.buttons():
            btn.setChecked(btn.objectName() == f"viewMode_{mode}")
        self._view.setVisible(mode == "normal")
        self._compare.setVisible(mode == "compare")
        if self._strip_container is not None:
            self._strip_container.setVisible(mode == "compare")
            self._strip.setVisible(mode == "compare")
        self._show_current()

    def set_pair_navigation(self, has_prev: bool, has_next: bool):
        """Приглушаем стрелки на краях списка групп."""
        if self._prev_pair is None or self._next_pair is None:
            return
        self._prev_pair.setEnabled(has_prev)
        self._next_pair.setEnabled(has_next)
        self._prev_pair.setIcon(
            self._themed_arrow_icon(left=True, muted=not has_prev)
        )
        self._next_pair.setIcon(
            self._themed_arrow_icon(left=False, muted=not has_next)
        )

    def _panel_delete_requested(self, panel: _ComparePanel):
        if panel.path:
            self.deleteRequested.emit([panel.path])

    def _delete_current(self):
        """Delete в режиме сравнения удаляет текущий дубликат, не эталон."""
        current = self._paths[self._pos] if 0 <= self._pos < len(self._paths) else None
        if current and current != self._reference:
            self.deleteRequested.emit([current])

    def show_photos(
        self,
        paths: list[str],
        index: int,
        reference: str | None = None,
        similarity: float | None = None,
    ):
        self._paths = list(paths)
        self._pos = max(0, min(index, len(self._paths) - 1))
        self._reference = reference
        self._similarity = similarity
        self._populate_strip()
        self._show_current()

    def _populate_strip(self):
        if getattr(self, "_strip", None) is None:
            return
        self._strip.clear()
        self._thumb_generation += 1
        generation = self._thumb_generation
        from app.imaging import is_video

        for row, p in enumerate(self._paths):
            self._strip.addPhoto(None, os.path.basename(p))
            if not is_video(p):
                # Декодирование уходит в пул: группа из сотен фото больше не
                # замораживает UI на время обхода всех исходников.
                self._thumb_pool.start(_InlineThumbTask(self._thumb_signals, row, p, generation))
        if 0 <= self._pos < self._strip.count():
            self._strip.setCurrentRow(self._pos)

    def _on_thumb_ready(self, row: int, image, generation: int):
        if getattr(self, "_strip", None) is None:
            return
        if generation != self._thumb_generation:
            return  # миниатюра от предыдущей группы
        from PySide6.QtGui import QIcon, QPixmap

        if 0 <= row < self._strip.count():
            self._strip.setIcon(row, QIcon(QPixmap.fromImage(image)))

    def shutdown(self):
        self._thumb_pool.waitForDone(3000)

    def _on_strip_chosen(self, row: int):
        if 0 <= row < len(self._paths) and row != self._pos:
            self._pos = row
            self._show_current()

    def _step(self, delta: int):
        pos = self._pos + delta
        if 0 <= pos < len(self._paths) and pos != self._pos:
            self._pos = pos
            self._show_current()
            if getattr(self, "_strip", None) is not None:
                self._strip.setCurrentRow(self._pos)

    def _photo_info(self, path: str, label: QLabel | None = None) -> str:
        try:
            size = human_size(os.path.getsize(path))
        except OSError:
            size = "—"
        try:
            dim = QImageReader(path).size()
            res = f"{dim.width()}×{dim.height()}" if dim.isValid() else "—"
        except Exception:
            res = "—"
        name = os.path.basename(path)
        pct_plain = ""
        pct = ""
        if self._similarity is not None:
            pct_plain = f" · {self._similarity:.1f} %"
            pct = (
                " &nbsp;·&nbsp; <span style='color:#ffc857;font-weight:bold'>"
                f"{self._similarity:.1f} %</span>"
            )
        folder_path = os.path.dirname(path)
        cross = len({
            os.path.dirname(p) for p in getattr(self, "_paths", ()) if p
        }) > 1
        if label is not None:
            # имя должно гарантированно помещаться в одну строку вместе с %;
            # метрики берём жирными — в подписи имя выделено <b>
            from PySide6.QtGui import QFontMetrics

            bold = label.font()
            bold.setBold(True)
            fm_bold = QFontMetrics(bold)
            plain = QFontMetrics(label.font())
            available = max(60, label.width() - 16)
            reserved = plain.horizontalAdvance(pct_plain) + 12 if pct_plain else 0
            name = fm_bold.elidedText(
                name, Qt.TextElideMode.ElideMiddle, max(20, available - reserved)
            )
            # путь на отдельной строке: усекаем по середине, полный путь — в тултипе
            meta = f"{size} · {res}"
            folder_raw = f"↔ {folder_path}" if cross else folder_path
            folder = plain.elidedText(
                folder_raw, Qt.TextElideMode.ElideMiddle, available
            )
            label.setToolTip(f"{path}\n{meta}")
        else:
            folder = f"↔ {folder_path}" if cross else folder_path
        folder_color = "#ffc857" if cross else "#7d8794"
        return (
            f"<b>{html.escape(name)}</b>{pct}<br>"
            f"<span style='color:#9aa4b2'>{html.escape(size)} &nbsp;·&nbsp; "
            f"{html.escape(res)}</span><br>"
            f"<span style='color:{folder_color}'>{html.escape(folder)}</span>"
        )

    def _show_current(self):
        if not self._paths:
            return
        path = self._paths[self._pos]
        if self._mode == "compare":
            ref = self._reference or (self._paths[0] if self._paths else path)
            ok = self._ref_panel.view.load(ref) and self._dup_panel.view.load(path)
            if not ref:
                ok = False
            self._ref_panel.set_path(ref)
            self._dup_panel.set_path(path if ref != path else None)
            self._ref_panel.info.setText(self._photo_info(ref, self._ref_panel.info))
            self._dup_panel.info.setText(self._photo_info(path, self._dup_panel.info))
        else:
            ok = self._view.load(path)
        if getattr(self, "_strip", None) is not None:
            self._strip.setCurrentRow(self._pos)
        try:
            size_str = human_size(os.path.getsize(path))
        except OSError:
            size_str = "—"
        text = (
            f"<b>{os.path.basename(path)}</b> &nbsp;·&nbsp; "
            f"{self._pos + 1} из {len(self._paths)} &nbsp;·&nbsp; {size_str}"
        )
        if not ok:
            text += " &nbsp;·&nbsp; не удалось загрузить"
        self._title.setText(text)
        self._prev.setEnabled(self._pos > 0)
        self._next.setEnabled(self._pos < len(self._paths) - 1)


class SampleDropWidget(QFrame):
    """Зона перетаскивания образца фото для поиска похожих."""

    fileDropped = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        self.lbl = QLabel(t('ui_dc63fa3a89f4', "Перетащите фото-образец сюда\nдля поиска похожих в базе"))
        self.lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.lbl)
        self.apply_theme()

    def apply_theme(self):
        pal = theme.current()
        self.setStyleSheet(
            "QFrame { "
            f"border: 2px dashed {pal['card_border']}; "
            "border-radius: 6px; background: transparent; } "
            f"QFrame:hover {{ border-color: {pal['accent']}; }}"
        )
        self.lbl.setStyleSheet(f"color: {pal['muted']}; font-size: 11px; border: none;")

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                p = url.toLocalFile()
                if os.path.isfile(p):
                    event.acceptProposedAction()
                    return
        event.ignore()

    def dropEvent(self, event: QDropEvent):
        for url in event.mimeData().urls():
            p = url.toLocalFile()
            if os.path.isfile(p):
                self.fileDropped.emit(p)
                break


class _SearchSignals(QObject):
    phase = Signal(str)
    progress = Signal(int, int, str)
    exactReady = Signal(list)
    similarReady = Signal(list)
    finished = Signal(bool)


class _BackgroundThread(QThread):
    """Тонкая обёртка над QThread для запуска произвольной функции.

    Заменяет «голые» ``threading.Thread`` в странице поиска дубликатов,
    чтобы жизненный цикл потока управлялся Qt и корректно дожидался
    завершения в ``_stop_search``.
    """

    def __init__(self, target, args=()):
        super().__init__()
        self._target = target
        self._args = args if args is not None else ()

    def run(self):
        try:
            self._target(*self._args)
        except Exception:  # noqa: BLE001
            import traceback

            traceback.print_exc()


# Потоки, которые не успели завершиться за таймаут _stop_search. Держим ссылки,
# иначе QThread может быть уничтожен во время работы (аварийное завершение).
_DRAINING_THREADS: list[QThread] = []


class DuplicatesPage(QWidget):
    _save_signature: tuple[int, int, int, int] | None  # подпись области на время поиска
    backRequested = Signal()
    folderRequested = Signal(str)  # перейти к папке в основной библиотеке
    photosDeleted = Signal(list)
    searchingChanged = Signal(bool)  # True — поиск begun, False — завершён
    _thumbReady = Signal(str, str, int, int, str)

    def __init__(
        self,
        catalog: Catalog,
        thumbs_dir: str,
        current_folder: str | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.catalog = catalog
        self.thumbs_dir = thumbs_dir
        self.current_folder = (
            os.path.normpath(current_folder) if current_folder else None
        )

        self._thumb_pool = ThreadPoolExecutor(max_workers=3)
        self._presenter = DuplicatesPresenter(self)
        # подпись области на время текущего поиска (см. _save_cache)
        self._save_signature = None
        # Новый 3-этапный контроллер поиска (единственный конвейер)
        self._new_ctrl: DuplicateSearchController | None = None
        self._new_ctrl = DuplicateSearchController(catalog, thumbs_dir, parent=self)
        self._new_ctrl.phaseChanged.connect(self._on_phase)
        self._new_ctrl.progressChanged.connect(self._on_progress)
        self._new_ctrl.finished.connect(self._on_new_finished)

        # Состояние поиска (живёт на странице, не в отдельном контроллере)
        self.exact_groups: list[list[str]] = []
        self.similar_groups: list[list[str]] = []
        # Полный (неотфильтрованный) список похожих групп: слайдер порога
        # фильтрует копию, поэтому движение ползунка в обе стороны работает
        # без повторного поиска.
        self._all_similar: list[list[str]] = []
        # Похожести из сохранённого кэша (колонка similarity): path -> % группы.
        # Позволяет фильтровать и показывать реальные проценты после перезапуска,
        # когда контроллер поиска уже не существует.
        self._cache_scores: dict[str, float] = {}
        self._info: dict[str, dict] = {}
        self._checked: set[str] = set()
        self._searched_once = False
        self.searching = False
        self._was_cancelled = False
        self._too_many = False
        # Порог ползунка: сохранённый пользователем (QSettings), при первом
        # запуске — 50 % по умолчанию. Загружается ДО построения UI, чтобы
        # слайдер, подпись и фильтрация результатов сразу опирались на него.
        self._threshold = self._load_threshold_setting()
        self._search_threshold = self._threshold
        self._thr_search_timer = QTimer(self)
        self._thr_search_timer.setSingleShot(True)
        self._thr_search_timer.setInterval(800)
        self._thr_search_timer.timeout.connect(self._rerun_for_threshold)
        logger.debug("loaded threshold from settings: %s", self._threshold)
        self._ref_rule = "folder"
        self._hash_note = ""
        self._partial_note = ""
        self._last_exact_on = True
        self._last_similar_on = True
        self._grid_syncing = False
        self._selected_path = None
        self._sort = "name"
        self._sort_desc = False
        self._thread = None  # совместимость со старыми тестами
        self._save_threads: list[QThread] = []
        self._snap = None  # старый снимок хешей (fallback для перекластеризации)
        self._edges = None  # старые ребра (fallback для перекластеризации)
        self.deleted_paths: list[str] = []

        self._build_ui()
        self._new_ctrl.tabs = self._tabs
        self._thumbReady.connect(self._grid_model.setThumb)
        self._connect()
        loaded = self._load_cached_results()
        self._update_views()
        self._update_delete_btn()
        if not loaded:
            self._hash_note_lbl.setText(t('ui_c94e7fe0053e', "Нет сохранённых результатов. Нажмите «Найти»."))
            self._hash_note_lbl.setVisible(True)

    def applyTheme(self):
        """Перекрасить элементы страницы под текущую палитру."""
        try:
            self._sample_drop.apply_theme()
        except Exception:
            logger.debug("sample drop theme update failed", exc_info=True)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)
        muted = f"color: {theme.current()['muted']};"

        header = QHBoxLayout()
        header.setSpacing(8)
        self._back_btn = QToolButton()
        self._back_btn.setText(t('ui_0e688a0be117', "← Назад в библиотеку"))
        self._back_btn.setToolTip(t('ui_297dd7e2a055', "Вернуться к основному просмотрщику библиотеки"))
        self._back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._back_btn.clicked.connect(self.backRequested.emit)
        header.addWidget(self._back_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        self._header_layout = header  # сохраняем ссылку для скрытия/показа
        root.addLayout(header)

        # Прогресс, фаза и управление живут в «Очереди задач» главного окна.
        # Локальную полосу и подпись фазы здесь не дублируем: в рабочей
        # области — одно спокойное сообщение о выполняющемся поиске.
        list_page = QWidget()
        list_l = QVBoxLayout(list_page)
        list_l.setContentsMargins(0, 0, 0, 0)
        list_l.setSpacing(root.spacing())

        splitter = QSplitter(Qt.Orientation.Horizontal)

        left = QWidget()
        left.setMinimumWidth(280)
        left.setMaximumWidth(420)
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)
        left_l.setSpacing(8)

        self._tabs = QTabWidget()

        def make_group_tab(hint: str, accept_photos: bool = False):
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 6, 0, 0)
            lay.setSpacing(6)
            # «Похожие» принимают дроп карточек из ленты (перегруппировка);
            # точные группы — файловое тождество, перетаскивание бессмысленно
            tree_cls = _GroupsTree if accept_photos else QTreeWidget
            tree = tree_cls()
            tree.setHeaderLabels(["Папка", "Файлов", "Похожесть"])
            tree.setAlternatingRowColors(True)
            tree.setRootIsDecorated(False)
            tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
            tree.setToolTip(hint)
            tree.setSortingEnabled(True)
            tree.sortByColumn(2, Qt.SortOrder.DescendingOrder)
            h = tree.header()
            h.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            h.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            h.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            empty = QLabel("")
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setWordWrap(True)
            empty.setStyleSheet(muted)
            lay.addWidget(tree, 1)
            lay.addWidget(empty, 1)
            tree.setVisible(False)
            return page, tree, empty

        page_e, self._groups_exact, self._empty_exact = make_group_tab(
            "Файлы с полностью одинаковым содержимым (SHA-256)."
        )
        self._tabs.addTab(page_e, "Точные")
        page_s, self._groups_similar, self._empty_similar = make_group_tab(
            "Визуально похожие кадры с поддержкой поворотов (0°, 90°, 180°, 270°).",
            accept_photos=True,
        )
        self._tabs.addTab(page_s, "Похожие")
        left_l.addWidget(self._tabs, 1)

        self._sample_drop = SampleDropWidget()
        left_l.addWidget(self._sample_drop)

        scope_box = QVBoxLayout()
        scope_box.setSpacing(2)
        scope_box.addWidget(QLabel(t('ui_fe655097b3c4', "Область:")))
        self._rb_library = QRadioButton(t('ui_9b1f64a4059c', "Вся библиотека"))
        self._rb_library.setChecked(self.current_folder is None)
        scope_box.addWidget(self._rb_library)
        self._rb_current = QRadioButton(
            f"Папка: {self.current_folder}" if self.current_folder else "Папка: не открыта"
        )
        self._rb_current.setEnabled(bool(self.current_folder))
        # восстанавливаем область, выбранную в прошлый раз: иначе после
        # перезапуска искали бы по всей библиотеке и не находили кэш папки
        try:
            from app.config import settings as _settings

            _saved_scope = str(_settings().value("duplicates/scope", "library"))
        except Exception:
            _saved_scope = "library"
        if _saved_scope == "folder" and self.current_folder:
            self._rb_current.setChecked(True)
        else:
            self._rb_library.setChecked(True)
        scope_box.addWidget(self._rb_current)
        left_l.addLayout(scope_box)

        thr_row = QHBoxLayout()
        thr_row.setSpacing(6)
        thr_row.addWidget(QLabel(t('ui_e63a6224ae59', "Похожести от:")))
        self._thr_slider = QSlider(Qt.Orientation.Horizontal)
        self._thr_slider.setRange(0, SIMILAR_MAX_THRESHOLD)
        self._thr_slider.setValue(self._threshold)
        # значение слайдера — допустимое расстояние в битах (больше бит = ниже
        # похожесть). Разворачиваем слайдер: влево — процент меньше (мягче),
        # вправо — больше (строже). invertedControls — чтобы то же происходило
        # со стрелками клавиатуры и колесом мыши.
        self._thr_slider.setInvertedAppearance(True)
        self._thr_slider.setInvertedControls(True)
        self._thr_slider.setToolTip(
            t('ui_d45344637dc3', "Влево — меньше сходство (больше результатов), вправо — строже")
        )
        self._thr_val = QLabel(f"{similarity_pct(self._threshold):.0f} %")
        self._thr_val.setMinimumWidth(44)
        thr_row.addWidget(self._thr_slider, 1)
        thr_row.addWidget(self._thr_val)
        left_l.addLayout(thr_row)

        self._hash_note_lbl = QLabel("")
        self._hash_note_lbl.setWordWrap(True)
        self._hash_note_lbl.setStyleSheet(muted + " font-size: 11px;")
        self._hash_note_lbl.setVisible(False)
        left_l.addWidget(self._hash_note_lbl)
        self._diag_lbl = QLabel("")
        self._diag_lbl.setWordWrap(True)
        self._diag_lbl.setStyleSheet(muted + " font-size: 11px;")
        self._diag_lbl.setVisible(False)
        left_l.addWidget(self._diag_lbl)
        if not HAVE_CV2:
            # показываем интерпретатор, которым запущено приложение: pip нужно
            # вызвать именно им, иначе библиотека встанет в другое окружение
            cv_hint = QLabel(
                "OpenCV не найден"
                + (f" ({CV2_ERROR})" if CV2_ERROR else "")
                + ".\nУстановите командой:\n"
                + f'"{sys.executable}" -m pip install opencv-python-headless numpy'
                + "\nи перезапустите приложение."
            )
            cv_hint.setWordWrap(True)
            cv_hint.setStyleSheet(muted + " font-size: 11px;")
            cv_hint.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            left_l.addWidget(cv_hint)

        ref_row = QHBoxLayout()
        ref_row.setSpacing(6)
        ref_row.addWidget(QLabel(t('ui_7237301eb2fd', "Эталон:")))
        self._ref_combo = QComboBox()
        self._ref_combo.addItem("Из текущей папки", "folder")
        self._ref_combo.addItem("По более новой дате", "date")
        ref_row.addWidget(self._ref_combo, 1)
        left_l.addLayout(ref_row)

        btn_box = QVBoxLayout()
        btn_box.setSpacing(6)
        self._btn_search = QPushButton(t('ui_ed6e1d0308c4', "Найти"))
        btn_box.addWidget(self._btn_search)
        self._mark_btn = QPushButton(t('ui_9e28cb4b321b', "Отметить всех в группе"))
        btn_box.addWidget(self._mark_btn)
        self._unmark_btn = QPushButton(t('ui_923a0e918387', "Снять все отметки"))
        btn_box.addWidget(self._unmark_btn)
        self._del_btn = QPushButton(t('ui_d13534512b55', "В Корзину (0)"))
        self._del_btn.setEnabled(False)
        btn_box.addWidget(self._del_btn)
        left_l.addLayout(btn_box)
        splitter.addWidget(left)

        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(8)
        self._group_lbl = QLabel(t('ui_579666be632b', "Файлы выбранной группы"))
        right_l.addWidget(self._group_lbl)
        self._grid_model = PhotoListModel(self.thumbs_dir)
        self._grid = PhotoGridView()
        self._grid.setModel(self._grid_model)
        self._grid.setCardSize("medium")
        right_l.addWidget(self._grid, 1)
        self._members_empty = QLabel("")
        self._members_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._members_empty.setWordWrap(True)
        self._members_empty.setStyleSheet(muted)
        right_l.addWidget(self._members_empty, 1)
        self._grid.setVisible(False)

        open_row = QHBoxLayout()
        open_row.setContentsMargins(12, 0, 0, 0)
        self._compare_btn = QPushButton(t('ui_50f98a1dbacf', "Сравнить с эталоном…"))
        self._compare_btn.setEnabled(False)
        open_row.addWidget(self._compare_btn)

        self._open_btn = QPushButton(t('ui_405006f3abe1', "Показать в папке"))
        self._open_btn.setEnabled(False)
        open_row.addWidget(self._open_btn)
        open_row.addStretch(1)
        right_l.addLayout(open_row)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([330, 640])
        list_l.addWidget(splitter, 1)
        self._stack = QStackedWidget()
        self._stack.addWidget(list_page)
        self._viewer = InlineViewer()
        self._viewer.closeRequested.connect(self._close_viewer)
        self._viewer.prevPairRequested.connect(lambda: self._open_adjacent_group(-1))
        self._viewer.nextPairRequested.connect(lambda: self._open_adjacent_group(1))
        self._viewer.deleteRequested.connect(self._delete_paths_from_viewer)
        from app.config import settings as get_settings
        view_mode = str(get_settings().value("duplicates/view_mode", "normal"))
        self._viewer.set_view_mode(view_mode if view_mode in ("normal", "compare") else "normal")
        self._stack.addWidget(self._viewer)
        root.addWidget(self._stack, 1)

    def _connect(self):
        self._tabs.currentChanged.connect(self._on_tab_changed)
        for tree in (self._groups_exact, self._groups_similar):
            tree.currentItemChanged.connect(lambda _cur, _prev, t=tree: self._on_group_selected(t))
            tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tree.customContextMenuRequested.connect(lambda pos, t=tree: self._on_group_context_menu(t, pos))
        self._grid.selectionModel().selectionChanged.connect(self._on_grid_selection_changed)
        self._grid.selectionModel().currentChanged.connect(self._on_grid_current_changed)
        self._grid.openRequested.connect(self._on_grid_open)
        self._grid.sectionOpenRequested.connect(self._show_folder_in_explorer)
        # дроп карточек на ленту — перенос файла в папку целевой секции
        self._grid.sectionDropRequested.connect(self._on_feed_drop)
        self._grid.setSectionDropEnabled(True)
        # перегруппировка: дроп карточки на группу в дереве «Похожие»
        self._groups_similar.photosRegrouped.connect(self._on_regroup)
        self._grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._grid.customContextMenuRequested.connect(self._on_grid_context_menu)
        self._grid_model.thumbRequested.connect(self._on_thumb_requested)
        # Повторный клик по «Найти» должен запускать поиск заново, а не
        # молча возвращаться к уже сохранённому кэшу.
        self._btn_search.clicked.connect(lambda: self._start_search(force=True))
        self._mark_btn.clicked.connect(self._mark_all_in_group)
        self._unmark_btn.clicked.connect(self._unmark_all)
        self._del_btn.clicked.connect(self._delete_checked)
        self._open_btn.clicked.connect(self._show_current_in_folder)
        self._compare_btn.clicked.connect(self._open_compare_dialog)
        self._sample_drop.fileDropped.connect(self._search_by_sample_file)
        for w in (self._rb_library, self._rb_current):
            w.toggled.connect(self._on_options_changed)
            w.toggled.connect(self._save_scope_pref)
        self._thr_timer = QTimer(self)
        self._thr_timer.setSingleShot(True)
        self._thr_timer.setInterval(250)
        self._thr_timer.timeout.connect(self._recluster)
        self._thr_slider.valueChanged.connect(self._on_threshold_changed)
        self._ref_combo.currentIndexChanged.connect(self._on_ref_rule_changed)

    def ensure_search(self):
        if not self.searching and not self._searched_once:
            self._start_search()

    def set_current_folder(self, path):
        path = os.path.normpath(path) if path else None
        changed = path != self.current_folder
        self.current_folder = path
        need_restart = False
        self._rb_library.blockSignals(True)
        self._rb_current.blockSignals(True)
        self._rb_current.setText(f"Папка: {path}" if path else "Папка: не открыта")
        self._rb_current.setEnabled(bool(path))
        if not path and self._rb_current.isChecked():
            self._rb_library.setChecked(True)
            need_restart = True
        self._rb_library.blockSignals(False)
        self._rb_current.blockSignals(False)
        if changed and self._rb_current.isChecked():
            need_restart = True
        if changed and self._searched_once and not self.searching:
            if self._load_cached_results():
                return
            if need_restart:
                self._start_search()
            elif self._info:
                self._rebuild_groups()
        elif need_restart and self._searched_once and not self.searching:
            self._start_search()

    def _stop_search(self):
        self._stop_new_search()

    def shutdown(self):
        """Только при выходе: остановить поиск и закрыть пул миниатюр.

        ThreadPoolExecutor без shutdown() держит потоки до конца процесса;
        уже запущенные задачи продолжают эмитить сигналы в отключённую
        модель, а atexit ждёт всю накопленную очередь.
        """
        if getattr(self, "_viewer", None) is not None:
            self._viewer.shutdown()
        self._stop_search()
        # Дождаться потока поиска: иначе он пишет в каталог и эмитит сигналы
        # уже после закрытия окна.
        ctrl = self._new_ctrl
        if ctrl is not None:
            if not ctrl.stop_and_wait(5.0):
                logger.warning("duplicate search thread still running at shutdown")
        # wait=True критично: задачи эмитят Qt-сигналы в модель, и если пул
        # ещё жив на момент уничтожения QApplication, процесс падает на
        # выходе «pure virtual method called».
        for thread in list(self._save_threads):
            if thread.isRunning() and not thread.wait(2000):
                logger.warning("duplicate cache save still running at shutdown")
        self._thumb_pool.shutdown(wait=True, cancel_futures=True)

    def _load_cached_results(self, allow_partial: bool = True) -> bool:
        """Показать сохранённый результат для текущей области.

        Сначала ищем свежий кэш (подпись области совпадает). Если его нет,
        показываем сохранённый ранее даже при изменившейся библиотеке: иначе
        любой фоновый скан (добавил/удалил файл) «стирал» бы результаты, и
        после перезапуска пользователь видел «Нет сохранённых результатов».

        ``allow_partial`` — разрешить показ незавершённого поиска (чекпойнты
        прерванного аварийно запуска). Кнопка «Найти» передаёт False: она
        обязана довести поиск до конца, а не показать те же частичные группы.
        """
        scope = self._scope()
        signature = self.catalog.scope_signature(scope)
        loaded = None
        stale = False
        # features_on до загрузки неизвестен (он хранится в самом кэше); в новом
        # конвейере геометрическая верификация (ORB) выполняется всегда, поэтому
        # пробуем оба варианта — иначе кэш, сохранённый со старым значением,
        # никогда не загружался бы. Порог тоже пробуем и текущий, и любой
        # сохранённый: ползунок мог сдвинуться после поиска, а фильтрация
        # по порогу теперь делается при показе (_recluster).
        for allow_stale in (False, True):
            for feat in (True, False):
                for thr in (self._threshold, None):
                    try:
                        loaded = self.catalog.load_duplicate_cache(
                            scope, thr, feat, signature,
                            allow_stale=allow_stale,
                            # fallback (thr=None): принимаем любой кэш, независимо
                            # от сохранённого порога. Кэш с БОЛЕЕ СТРОГИМ порогом
                            # (меньше бит = выше %) — это подмножество пар, все они
                            # проходят и новый мягкий порог. Кэш с БОЛЕЕ МЯГКИМ
                            # порогом — надмножество, отфильтруем в _recluster.
                            # В обоих случаях показ корректен.
                            min_threshold=0,
                        )
                    except Exception:
                        logger.debug("swallowed exception", exc_info=True)
                        loaded = None
                    if loaded is not None:
                        break
                if loaded is not None:
                    break
            if loaded is not None:
                stale = allow_stale
                break
        if loaded is None:
            if allow_partial and self._load_partial_results(scope):
                return True
            return False
        exact, similar, _cached_features, similar_scores = loaded
        # Раньше кэш без оценок similarity считался невалидным и отбрасывался.
        # Теперь dHash из GUI убран, поэтому «нет оценки» — это просто
        # неизвестный процент: показываем группы, а _recluster не режет их
        # по ползунку (см. проверку real <= 0).
        # Реальные похожести из кэша: используются для показа процентов и
        # фильтрации по ползунку после перезапуска (когда контроллера нет).
        self._cache_scores = {}
        # strict=False: у legacy-кэша длина списка оценок может не совпадать
        for g, score in zip(similar, similar_scores, strict=False):
            if score is None:
                continue
            for p in g:
                self._cache_scores[p] = float(score)
        paths = {p for g in (exact + similar) for p in g if isinstance(p, str)}
        self._info = self.catalog.photo_infos(list(paths))
        self.exact_groups = [g for g in ([p for p in g if p in self._info] for g in exact) if len(g) >= 2]
        self._all_similar = [g for g in ([p for p in g if p in self._info] for g in similar) if len(g) >= 2]
        self._searched_once = True
        self._was_cancelled = False
        self._too_many = False
        if stale:
            self._partial_note = (
                "Библиотека изменилась после поиска — результаты могут быть неполными. "
                "Нажмите «Найти», чтобы обновить."
            )
        else:
            self._partial_note = ""
        self._hash_note = ""
        self._recluster()
        # предупреждение показываем сразу: _load_cached_results вызывается и при
        # смене папки, где отдельного обновления подписи нет
        self._hash_note_lbl.setText(self._partial_note)
        self._hash_note_lbl.setVisible(bool(self._partial_note))
        return True

    def _load_partial_results(self, scope: str | None) -> bool:
        """Показать результаты незавершённого поиска (чекпойнты).

        Пока идёт поиск, найденные пары периодически пишутся в
        ``sim.duplicate_cache_groups`` с ``features_on=0`` и без подписи
        области — полный кэш их не видит, поэтому после аварийного закрытия
        приложения они доступны только здесь. Пары сшиваются в группы
        (файлы, связанные парами, попадают в одну), чтобы не показывать
        вместо кластеров сотни отдельных пар.
        """
        try:
            # pending — пары до этапа В: показываем их только при
            # восстановлении, в обычный кэш они не попадают
            partial = self.catalog.load_partial_duplicate_cache(
                scope, include_pending=True
            )
        except Exception:
            logger.debug("partial duplicate cache load failed", exc_info=True)
            return False
        if not partial:
            return False
        _exact, similar = partial
        paths = {p for g in similar for p in g if isinstance(p, str)}
        if not paths:
            return False
        self._info = self.catalog.photo_infos(sorted(paths))
        # Чекпойнт хранит каждую пару отдельной группой — сшиваем их в
        # компоненты связности (как _cluster по подтверждённым рёбрам).
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            root = x
            while parent[root] != root:
                root = parent[root]
            while parent[x] != root:
                parent[x], x = root, parent[x]
            return root

        for g in similar:
            alive = [p for p in g if p in self._info]
            if len(alive) < 2:
                continue
            for p in alive[1:]:
                ra, rb = find(alive[0]), find(p)
                if ra != rb:
                    parent[rb] = ra
        comps: dict[str, list[str]] = {}
        for p in parent:
            comps.setdefault(find(p), []).append(p)
        groups = [sorted(c) for c in comps.values() if len(c) >= 2]
        if not groups:
            return False
        groups.sort(key=len, reverse=True)
        self.exact_groups = []
        self._all_similar = groups
        self._cache_scores = {}
        self._searched_once = True
        self._too_many = False
        self._hash_note = ""
        self._partial_note = (
            "Поиск был прерван: показаны уже найденные группы. "
            "Нажмите «Найти», чтобы завершить."
        )
        self._recluster()
        self._hash_note_lbl.setText(self._partial_note)
        self._hash_note_lbl.setVisible(True)
        return True

    def _prune_tree(self, tree: QTreeWidget, gone: set[str]):
        """Убрать удалённые пути из дерева, сохранив уцелевшие группы."""
        cur = tree.currentItem()
        old_row = tree.indexFromItem(cur).row() if cur is not None else -1
        removed = False
        for row in reversed(range(tree.topLevelItemCount())):
            item = tree.topLevelItem(row)
            if item is None:
                continue
            paths = list(item.data(0, _ROLE_PATH) or ())
            kept = [p for p in paths if p not in gone]
            if len(kept) == len(paths):
                continue
            if len(kept) < 2:
                tree.takeTopLevelItem(row)
                removed = True
                continue
            # группа ещё жива: обновляем пути/счётчик, оставляя её выбранной
            item.setData(0, _ROLE_PATH, tuple(kept))
            item.setText(1, str(len(kept)))
            label = self._group_folder_label(kept, self._info)
            folders = {
                self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in kept
            }
            if len(folders) > 1:
                label += f" · {len(folders)} {_plural_folders(len(folders))}"
                from app.duplicates_presenter import _cross_folder_icon

                item.setIcon(0, _cross_folder_icon())
            item.setText(0, label)
        if removed:
            count = tree.topLevelItemCount()
            if count:
                tree.setCurrentItem(tree.topLevelItem(min(old_row, count - 1)) if old_row >= 0 else tree.topLevelItem(0))

    def _save_cache_async(self):
        """Переписать кэш дубликатов в фоне после удаления файлов."""
        scope = self._scope()
        signature = self.catalog.scope_signature(scope)
        self._save_signature = signature
        threshold = self._threshold
        exact = [list(g) for g in self.exact_groups]
        similar = [list(g) for g in self.similar_groups]
        scores = [self._real_group_pct(g) for g in self.similar_groups]

        def _write():
            self.catalog.save_duplicate_cache(
                scope, threshold, True, signature, exact, similar, scores
            )

        thread = _BackgroundThread(_write)
        self._save_threads.append(thread)
        thread.finished.connect(
            lambda t=thread: self._save_threads.remove(t) if t in self._save_threads else None
        )
        thread.start()

    def _save_cache(self, force: bool = False):
        """Сохранить результаты поиска дубликатов в базу данных.

        ``force`` — сохранить даже пустой результат (завершённый поиск, который
        ничего не нашёл, должен очистить старый кэш). При отмене пустой
        результат не пишем, чтобы не затереть найденное ранее.
        """
        if not force and not self.exact_groups and not self.similar_groups:
            return
        try:
            # подпись области считается один раз на поиск: scope_signature —
            # это COUNT/SUM/MIN/MAX по сотням тысяч строк, а промежуточные
            # сохранения идут каждые несколько секунд
            signature = self._save_signature
            if signature is None:
                signature = self.catalog.scope_signature(self._scope())
            self.catalog.save_duplicate_cache(
                self._scope(),
                self._threshold,
                # ORB-верификация в новом конвейере выполняется всегда —
                # бит features_on в метаданных кэша оставляем для схемы БД
                True,
                signature,
                self.exact_groups,
                self.similar_groups,
                # реальные похожести групп — для показа процентов и
                # фильтрации по ползунку после перезапуска
                [self._real_group_pct(g) for g in self.similar_groups],
            )
        except Exception:
            # раньше ошибка глоталась на уровне debug — пользователь не узнавал,
            # что результаты не сохранились
            logger.warning(t('ui_60586a904179', "не удалось сохранить результаты дубликатов"), exc_info=True)

    def _scope(self) -> str | None:
        if self._rb_library.isChecked():
            return None
        return self.current_folder

    def _save_scope_pref(self, _checked: bool = False):
        """Запомнить выбранную область поиска (вся библиотека / текущая папка)."""
        try:
            from app.config import settings as _settings

            s = _settings()
            s.setValue(
                "duplicates/scope",
                "library" if self._rb_library.isChecked() else "folder",
            )
            s.sync()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)

    def _on_options_changed(self, _checked: bool):
        if not self.searching and self._searched_once:
            self._start_search()

    def _search_by_sample_file(self, sample_path: str):
        sample_dh = dhash_file(sample_path)
        if not sample_dh:
            QMessageBox.warning(self, t('ui_72aecd9ad856', "Ошибка"), t('ui_eed6c2f6d1c1', "Не удалось прочитать файл-образец."))
            return

        snap = self._snap
        if snap is None:  # поиска ещё не было — берём хеши всей библиотеки из кэша
            snap = HashSnapshot.from_rows(self.catalog.search_rows(None))
        matched_paths = snap.matches_for(sample_dh, self._threshold)

        if not matched_paths:
            QMessageBox.information(
                self, t('ui_2e6e25a562c8', "Поиск по образцу"),
                f"В базе не найдено похожих файлов для «{os.path.basename(sample_path)}»."
            )
            return

        self._ensure_info([matched_paths])
        self._all_similar.insert(0, matched_paths)
        self.similar_groups.insert(0, matched_paths)
        self._tabs.setCurrentIndex(1)
        self._rebuild_groups()
        QMessageBox.information(
            self, t('ui_2e6e25a562c8', "Поиск по образцу"),
            f"Найдено похожих файлов в базе: {len(matched_paths)}"
        )

    def _load_threshold_setting(self) -> int:
        """Порог ползунка из настроек; по умолчанию 50 % (DEFAULT_SIMILAR_THRESHOLD)."""
        try:
            val = as_int(
                settings().value(
                    "duplicates/similarity_threshold", DEFAULT_SIMILAR_THRESHOLD
                ),
                DEFAULT_SIMILAR_THRESHOLD,
            )
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            val = DEFAULT_SIMILAR_THRESHOLD
        return max(0, min(SIMILAR_MAX_THRESHOLD, val))

    def _save_threshold_setting(self) -> None:
        """Запомнить порог ползунка — применяется и после перезапуска."""
        try:
            s = settings()
            s.setValue("duplicates/similarity_threshold", int(self._threshold))
            s.sync()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)

    def _on_threshold_changed(self, bits: int):
        self._threshold = bits
        self._thr_val.setText(f"{similarity_pct(bits):.0f} %")
        self._save_threshold_setting()
        # пересборка групп — после паузы, чтобы не считать на каждый шаг ползунка
        self._thr_timer.start()
        # Ослабление порога не может вернуть пары, отсеянные во время поиска,
        # поэтому для «больше результатов» запускаем поиск заново.
        if self._searched_once and bits < self._search_threshold:
            self._thr_search_timer.start()
        else:
            self._thr_search_timer.stop()

    def _rerun_for_threshold(self):
        if not self.searching:
            self._start_new_search()

    def _on_ref_rule_changed(self, _index: int):
        self._ref_rule = self._ref_combo.currentData() or "date"
        if self.searching or not self._info:
            return
        self._recluster()

    # --- локальная логика (ранее delegates к DuplicatesController) ---

    def _cluster(self) -> list[list[str]]:
        """Возвращает группы похожих: перекластеризация из старого снимка +
        рёбер (fallback для тестов), мастер-список последнего поиска,
        контроллер, либо показанный ранее список."""
        if self._snap is not None and self._edges is not None:
            return self._cluster_from_edges()
        if self._all_similar:
            return self._all_similar
        if self._new_ctrl is not None and self._new_ctrl.similar_groups:
            return self._new_ctrl.similar_groups
        return self.similar_groups

    def _cluster_from_edges(self) -> list[list[str]]:
        """Перекластеризация по старым ребрам с текущим порогом (_threshold)."""
        from app.hashindex import cluster_edges
        _max_d, ii, jj, dd = self._edges
        keep = dd <= self._threshold
        ii2, jj2, dd2 = ii[keep], jj[keep], dd[keep]
        alive = self._snap.alive
        live = alive[ii2] & alive[jj2]
        ii2, jj2, dd2 = ii2[live], jj2[live], dd2[live]
        if len(ii2) == 0:
            return []
        groups = cluster_edges(
            len(self._snap), (ii2, jj2, dd2), self._threshold, [], self._prefer_idx
        )
        return [
            [self._snap.paths[i] for i in g] for g in groups if len(g) >= 2
        ]

    def _prefer_idx(self, idxs: list[int]) -> int:
        """Выбор эталона по правилу пользователя (папка / дата)."""
        snap = getattr(self, "_snap", None)
        if snap is None or not idxs:
            return idxs[0] if idxs else -1
        paths = [snap.paths[i] for i in idxs]
        ref = self._rule_reference(paths)
        return idxs[paths.index(ref)]

    def _pair_pct(self, a: str, b: str) -> float | None:
        """Сходство пары: из попарной таблицы нового контроллера,
        либо из dHash-расстояния.

        Точные дубликаты (dHash расстояние 0) возвращают 100%.
        Для остальных пар используется семантическое сходство из контроллера,
        либо dHash-расстояние как fallback.
        """
        # ВАЖНО: этот метод вызывается из GUI-потока для каждой пары каждой
        # группы. Читать dHash с диска здесь нельзя — на 500 тыс. пар это
        # часы блокировки интерфейса (фактический завис после поиска).
        # Используем только уже посчитанные в памяти значения.
        if self._new_ctrl is not None:
            pct = self._new_ctrl.pair_pct.get((a, b))
            if pct is not None:
                return pct * 100.0 if pct <= 1.0 else pct
            # точные дубликаты: одинаковый pHash из контроллера
            ph = self._new_ctrl.phash_by_path
            ha, hb = ph.get(a), ph.get(b)
            if ha and hb and ha == hb:
                return 100.0

        # Реальные похожести из кэша результатов (после перезапуска).
        if self._cache_scores:
            va = self._cache_scores.get(a)
            if va is not None and va == self._cache_scores.get(b):
                return va

        # Fallback на старый снимок хешей (уже в памяти, без диска)
        snap = getattr(self, "_snap", None)
        if snap is not None:
            d_snap = snap.distance_paths(a, b)
            if d_snap is not None:
                return similarity_pct(d_snap)
        return None

    def _is_feature_only(self, a: str, b: str) -> bool:
        """В новом конвейере признаки уже учтены при построении групп."""
        return False

    def _mtime_of(self, path: str) -> int:
        info = self._info.get(path)
        return info.get("mtime", 0) if info else 0

    def _ensure_info(self, groups):
        from app.duplicates_util import fill_missing_dimensions

        need = [p for g in groups for p in g if p not in self._info]
        if need:
            self._info.update(self.catalog.photo_infos(need))
        fill_missing_dimensions(self.catalog, self._info, [p for g in groups for p in g])

    @staticmethod
    def _group_folder_label(paths: list[str], info: dict) -> str:
        folders = sorted({info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths})
        if not folders:
            return "Неизвестно"
        if len(folders) == 1:
            return os.path.basename(folders[0]) or folders[0]
        # дубли в разных папках: показываем пару (пару папок), а не общего
        # предка — иначе «data» скрывает главное: копии разложены по папкам
        common = os.path.commonpath([f for f in folders if f]) or ""
        parts = []
        for f in folders:
            rel = os.path.relpath(f, common) if common else f
            parts.append(os.path.basename(f) if rel == "." else rel)
        label = f"{parts[0]} ↔ {parts[1]}"
        if len(parts) > 2:
            label += f" · +{len(parts) - 2}"
        return label

    def _group_similarity_pct(self, paths: list[str]) -> float | None:
        ref = self._reference_of(paths, True)
        pcts = []
        for p in paths:
            if p != ref:
                pct = self._pair_pct(ref, p)
                if pct is not None:
                    pcts.append(pct)
        if not pcts:
            # Оценки нет: 0 % вводил в заблуждение при высоком пороге ползунка.
            return None
        return sum(pcts) / len(pcts)

    def _rule_reference(self, paths: list[str]) -> str:
        """Эталон по выбранному правилу (папка / более новая дата)."""
        mtime = self._mtime_of
        if self._ref_rule == "folder" and self.current_folder:
            cur = os.path.normpath(self.current_folder)
            in_scope = [
                p for p in paths
                if _is_within(self._info.get(p, {}).get("folder") or os.path.dirname(p), cur)
            ]
            if in_scope:
                return max(in_scope, key=lambda p: (int(mtime(p) or 0), p))
        # mtime у копий часто совпадает до секунды: без детерминированного
        # tie-break эталон зависел от порядка файлов в группе.
        return max(paths, key=lambda p: (int(mtime(p) or 0), p))

    def _reference_of(self, paths: list[str], similar: bool | None = None) -> str:
        if similar is None:
            similar = self._tabs.currentIndex() == 1
        if similar and paths:
            return paths[0]
        return self._rule_reference(paths)

    def _real_group_pct(self, paths: list[str]) -> float | None:
        """Реальная (семантическая/верифицированная) похожесть группы в %.

        Берётся из попарной таблицы контроллера поиска либо из кэша,
        сохранённого в БД (колонка similarity). dHash-оценка тут НЕ годится:
        она не видит обрезанные/перекодированные копии и может давать 50 %
        для пары, которую ORB подтвердил на 92 %.
        Возвращает None, если реальных оценок для группы нет.
        """
        if not paths:
            return None
        ref = paths[0]
        vals: list[float] = []
        if self._new_ctrl is not None:
            vals = [
                self._new_ctrl.pair_pct.get((ref, p))
                for p in paths if p != ref
            ]
            vals = [v for v in vals if v is not None]
            vals = [v * 100.0 if v <= 1.0 else v for v in vals]
        if not vals:
            # Контроллер без оценок для этой группы (например, только что
            # создан, а группа загружена из кэша) — берём сохранённые проценты.
            cached = [self._cache_scores.get(p) for p in paths if p != ref]
            if cached and all(v is not None for v in cached):
                return sum(cached) / len(cached)
            return None
        return sum(vals) / len(vals)

    def _recluster(self):
        """Пересобрать группы с текущим порогом (без повторного поиска)."""
        if self.searching:
            return
        src = self._cluster()
        # Жёсткое отсечение по ползунку: группа показывается, только если её
        # реальная похожесть (семантика/ORB) не ниже значения ползунка.
        # Группы без оценки не показываем: пользователь видит 83 % и ждёт
        # именно 83+ %, а не набор «неизвестно» + «90 %».
        min_pct = similarity_pct(self._threshold)
        kept = []
        for g in src:
            real = self._real_group_pct(g)
            if real is not None and real > 0 and real >= min_pct:
                kept.append(g)
        self.similar_groups = kept
        self._ensure_info(self.similar_groups)
        self._rebuild_groups()








    def _begin_work(self, text: str):
        """Общий вход в фоновую работу страницы: флаги, блокировка кнопок, подсказка."""
        self.searching = True
        self.searchingChanged.emit(True)
        self._was_cancelled = False
        self._set_controls_enabled(False)
        # Прогресс, фаза и управление живут в «Очереди задач» главного окна.
        # В рабочей области — только одно сообщение без шкалы и без счётчиков.
        self._grid.setVisible(False)
        self._members_empty.setText(text)
        self._members_empty.setVisible(True)
        self._group_lbl.setText(t('ui_579666be632b', "Файлы выбранной группы"))
        self._group_lbl.setToolTip("")

    def _start_worker(self, target, *args, text: str = "Подготовка…"):
        self._begin_work(text)
        self._thread = _BackgroundThread(target, args)
        self._thread.start()

    def _start_search(self, rebuild: bool = False, force: bool = False):
        if self.searching:
            return
        # Кэш показываем только при автоматическом входе/смене параметров.
        # Явный клик «Найти» (force=True) обязан запустить поиск заново —
        # иначе повторное нажатие выглядело как неработающая кнопка.
        if not rebuild and not force and self._load_cached_results(allow_partial=False):
            return
        self._start_new_search(rebuild=rebuild)

    def start_rebuild(self):
        """Публичный метод для перехеширования (вызывается из тестов и внешнего кода)."""
        self._start_search(rebuild=True)

    def _start_new_search(self, rebuild: bool = False):
        """Запуск нового 3-этапного поиска (DuplicateSearchController)."""
        if self._new_ctrl is not None and self._new_ctrl.searching:
            return
        self._searched_once = True
        self._info = {}
        self.exact_groups = []
        self.similar_groups = []
        self._all_similar = []
        # Оценки прошлого кэша больше не соответствуют новому поиску
        self._cache_scores = {}
        self._stack.setCurrentIndex(0)
        for i in range(self._header_layout.count()):
            item = self._header_layout.itemAt(i)
            if item.widget():
                item.widget().show()
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        self._checked.clear()

        # radio-кнопки области не в QButtonGroup, поэтому читаем состояние
        # напрямую: если выбрана «Папка» — ищем в ней, иначе — всю библиотеку
        scope = self.current_folder if self._rb_current.isChecked() else None

        # Порог поиска задаётся в настройках и не зависит от ползунка:
        # ползунок в главном окне лишь фильтрует уже найденные группы по их
        # реальной оценке. Так «83 %» означает именно 83+ %, а не «ищем всё,
        # а потом показываем то, что прошло по другой шкале».
        search_pct = as_int(settings().value("duplicates/search_threshold_pct", 70), 70)
        search_bits = max(0, min(SIMILAR_MAX_THRESHOLD, round(64 * (1 - search_pct / 100.0))))
        self._search_threshold = search_bits
        semantic_threshold = semantic_threshold_from_similarity(similarity_pct(search_bits))

        config = SearchConfig(
            scope=scope,
            use_faces=True,
            use_objects=True,
            phash_tolerance=SIMILAR_PHASH_TOLERANCE,
            semantic_threshold=semantic_threshold,
            rebuild=rebuild,
            embedding_space=str(settings().value("duplicates/embedding_space", "dinov2_small")),
        )

        self._begin_work(
            "Выполняется поиск дубликатов…\n"
            "Прогресс и управление задачей — в «Очереди задач»."
        )
        # очистить прошлые группы: во время поиска не должно быть старых строк
        self._rebuild_groups()
        if rebuild:
            self.catalog.clear_semantic(scope)
        self._new_ctrl.start(config)

    def _stop_new_search(self):
        if self._new_ctrl is not None:
            self._new_ctrl.stop()

    def _on_new_finished(self, cancelled: bool):
        self.searching = False
        self._was_cancelled = bool(cancelled)
        self.searchingChanged.emit(False)
        self._set_controls_enabled(True)
        if self._new_ctrl is not None:
            self.exact_groups = self._new_ctrl.exact_groups
            # Полный список — в мастер-хранилище, similar_groups собирает
            # _recluster с учётом порога ползунка.
            self._all_similar = self._new_ctrl.similar_groups
            # При отмене пытаемся восстановить частично сохранённые результаты из БД,
            # чтобы не потерять уже вычисленные группы.
            if cancelled:
                partial = self.catalog.load_partial_duplicate_cache(self._scope())
                if partial is not None:
                    partial_exact, partial_similar = partial
                    # Объединяем с уже полученными (частичное сохранение могло
                    # дублировать последние группы — берём объединение).
                    self.exact_groups = self._merge_groups(self.exact_groups, partial_exact)
                    self._all_similar = self._merge_groups(self._all_similar, partial_similar)
            # Заполняем _info для совместимости с остальным UI (лента, отметки)
            all_paths = {p for g in (self.exact_groups + self._all_similar) for p in g}
            if all_paths:
                self._info = self.catalog.photo_infos(sorted(all_paths))
        # Отменённый поиск не должен стирать с экрана прежний результат:
        # если новый поиск ничего не успел найти, возвращаем сохранённый кэш.
        if cancelled and not (self.exact_groups or self._all_similar):
            if self._load_cached_results():
                self._was_cancelled = True
                self._hash_note_lbl.setText(
                    t('ui_e27d5f972b1f', "Поиск прерван — показан результат из сохранённого кэша")
                )
                self._hash_note_lbl.setVisible(True)
                self._update_delete_btn()
                return
        # Персистентность: сохраняем результаты поиска в БД (они же — то,
        # что показывает вкладка «Похожие»: _recluster уже отфильтровал
        # группы по ползунку). При отмене пустой результат НЕ пишем —
        # save_duplicate_cache сначала удаляет все группы области, и пустая
        # запись стёрла бы сохранённый ранее результат безвозвратно.
        self._recluster()
        if not cancelled or self.exact_groups or self.similar_groups:
            self._save_cache(force=not cancelled)
        self._update_delete_btn()
        note = "Поиск прерван" if cancelled else "Готово"
        ctrl = self._new_ctrl
        if ctrl is not None and getattr(ctrl, "_lazy_semantic", False):
            # Пользователь должен понимать, почему «похожие» стали строже
            # на большой библиотеке, и знать, как получить мягкий порог.
            note += (
                " · Большая библиотека: порог «похожих» автоматически "
                "ужесточён до 0.95 (иначе пар было бы миллиарды). "
                "Для мягкого порога выберите конкретную папку."
            )
        self._hash_note_lbl.setText(note)
        self._hash_note_lbl.setVisible(True)

    @staticmethod
    def _merge_groups(
        current: list[list[str]], partial: list[list[str]]
    ) -> list[list[str]]:
        """Объединить текущие группы с частично сохранёнными, исключая дубли."""
        seen: set[frozenset[str]] = {frozenset(g) for g in current}
        merged = [list(g) for g in current]
        for g in partial:
            fs = frozenset(g)
            if fs not in seen:
                merged.append(list(g))
                seen.add(fs)
        return merged


    def _on_phase(self, _text: str):
        """Прогресс и фаза живут в «Очереди задач» — локально не дублируем."""
        # Подсказка в рабочей области уже показывает общее сообщение о поиске.

    def _on_progress(self, _done: int, _total: int, _name: str):
        """Прогресс живёт в «Очереди задач» — локально не дублируем."""
        # Никаких локальных полос: единственный источник правды — очередь задач.

    def _set_controls_enabled(self, enabled: bool):
        for w in (
            self._rb_library, self._rb_current, self._thr_slider,
            self._ref_combo, self._btn_search,
            self._mark_btn, self._unmark_btn,
        ):
            w.setEnabled(enabled)
        self._update_delete_btn()

    def _active_groups_tree(self) -> QTreeWidget:
        return self._groups_exact if self._tabs.currentIndex() == 0 else self._groups_similar

    def _rebuild_groups(self):
        self._presenter.rebuild_groups()

    def _fill_groups(self, tree, groups, similar: bool):
        self._presenter.fill_groups(tree, groups, similar)

    def _update_views(self):
        self._tabs.setTabText(0, self._tab_title("Точные", self.exact_groups, self._last_exact_on))
        self._tabs.setTabText(1, self._tab_title("Похожие", self.similar_groups, self._last_similar_on))
        self._groups_exact.setVisible(bool(self.exact_groups))
        self._empty_exact.setVisible(not self.exact_groups)
        if not self.exact_groups:
            self._empty_exact.setText(self._empty_text(self._searched_once))
        self._groups_similar.setVisible(bool(self.similar_groups))
        self._empty_similar.setVisible(not self.similar_groups)
        if not self.similar_groups:
            self._empty_similar.setText(self._empty_text(self._searched_once))

    def _tab_title(self, base: str, groups: list, on: bool) -> str:
        if self.searching:
            return f"{base} (…)"
        if not on:
            return f"{base} (выкл)"
        return f"{base} ({len(groups)})"

    def _empty_text(self, on: bool) -> str:
        if self.searching:
            return "Идёт поиск…"
        if not on:
            return "Поиск не запускался. Нажмите «Найти» слева."
        if self._was_cancelled:
            return "Поиск прерван"
        if self._too_many:
            return "Слишком много совпадений при таком пороге — сдвиньте слайдер вправо"
        return "Дубликатов не найдено"

    def _on_tab_changed(self, _index: int):
        self._rebuild_feed()

    def set_thumb_size(self, key: str, px: int | None = None):
        """Размер эскизов из общего меню «Вид» — одинаковый для ленты и дубликатов."""
        if key not in ("small", "medium", "large", "huge"):
            return
        if px is None:
            px = thumb_size_px(key)
        self._grid.setCardSize(key)
        self._grid_model.thumb_size = px
        self._rebuild_feed()

    def set_sort(self, key: str, desc: bool = False):
        self._sort = key
        self._sort_desc = desc
        self._rebuild_feed()

    def _on_group_selected(self, tree: QTreeWidget):
        if tree is not self._active_groups_tree():
            return
        item = tree.currentItem()
        paths = set(item.data(0, _ROLE_PATH)) if item is not None else set()
        # отметки действуют только в выбранной группе: при смене группы
        # всё отмеченное в других группах сбрасывается
        if paths:
            self._checked &= paths
        self._rebuild_feed()

    def _group_feed(
        self, paths: list[str], similar: bool
    ) -> tuple[list[dict], dict[int, dict]]:
        ref = self._reference_of(list(paths), similar)
        folders = {
            self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths
        }
        cross_folder = len(folders) > 1

        def sim_pct(p: str) -> float:
            pct = self._pair_pct(ref, p) if similar else None
            return 100.0 if pct is None else pct

        def note_of(p: str) -> str:
            if p == ref:
                return "эталон"
            if similar:
                note = f"{sim_pct(p):.0f} %"
                if self._is_feature_only(ref, p):
                    note += " · по признакам"
                return note
            return ""

        rows = []
        for p in paths:
            row = self._info.get(p, {})
            rows.append({
                "path": p,
                "name": os.path.basename(p),
                "folder": row.get("folder") or os.path.dirname(p),
                "size": row.get("size", 0),
                "mtime": row.get("mtime", 0),
                "thumb": row.get("thumb"),
                "width": row.get("width"),
                "height": row.get("height"),
                "exif_dt": row.get("exif_dt"),
                "duration": row.get("duration"),
                "note": note_of(p),
                "cross_folder": cross_folder,
            })
        if self._sort == "name":
            # по имени: эталон первым, его папка — первой группой, внутри папок — по имени
            # (направление учитывается); порядок папок стабильный
            ref_folder = self._info.get(ref, {}).get("folder") or os.path.dirname(ref)
            rows.sort(key=lambda ph: ph["name"].lower(), reverse=self._sort_desc)
            rows.sort(key=lambda ph: (0 if ph["folder"] == ref_folder else 1, ph["folder"].lower()))
            rows.sort(key=lambda ph: 0 if ph["path"] == ref else 1)
        else:
            # по дате/размеру: строгий глобальный порядок, без закрепления эталона —
            # самый большой (или новый) файл действительно оказывается первым
            key = (lambda ph: ph["mtime"]) if self._sort == "date" else (lambda ph: ph["size"])
            rows.sort(key=lambda ph: (key(ph), ph["path"]), reverse=self._sort_desc)
        return rows, self._folder_sections(rows)

    def _folder_sections(self, photos: list[dict]) -> dict[int, dict]:
        """Заголовки папок там, где папка меняется (порядок списка не перестраивается)."""
        folders = {ph["folder"] for ph in photos}
        sections: dict[int, dict] = {}
        if len(folders) <= 1:
            return sections
        counts = Counter(ph["folder"] for ph in photos)
        prev = None
        for i, ph in enumerate(photos):
            if ph["folder"] != prev:
                prev = ph["folder"]
                sections[i] = {
                    "path": ph["folder"],
                    "name": os.path.basename(ph["folder"]) or ph["folder"],
                    "count": counts[ph["folder"]],
                }
        return sections

    def _rebuild_feed(self):
        tree = self._active_groups_tree()
        item = tree.currentItem()
        paths = list(item.data(0, _ROLE_PATH)) if item is not None else []
        similar = self._tabs.currentIndex() == 1
        word = "похожи" if similar else "идентичны"
        self._update_delete_btn()
        if not paths:
            self._grid.setVisible(False)
            self._members_empty.setVisible(True)
            if self.searching:
                self._members_empty.setText(
                    t('ui_1197c21d90ed', "Выполняется поиск дубликатов…\nПрогресс и управление задачей — в «Очереди задач».")
                )
            else:
                self._members_empty.setText(
                    self._empty_text(self._last_similar_on if similar else self._last_exact_on)
                    if not tree.topLevelItemCount()
                    else "Выберите группу слева"
                )
            self._group_lbl.setText(t('ui_579666be632b', "Файлы выбранной группы"))
            self._group_lbl.setToolTip("")
            self._open_btn.setEnabled(False)
            self._compare_btn.setEnabled(False)
            self._selected_path = None
            return
        name = self._group_folder_label(paths, self._info)
        folders = sorted({
            self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths
        })
        if len(folders) > 1:
            common = os.path.commonpath([f for f in folders if f]) or ""
            self._group_lbl.setToolTip(
                "Папки:\n" + "\n".join(folders) + f"\nОбщий предок: {common}"
            )
        else:
            self._group_lbl.setToolTip("")
        ref = self._reference_of(paths, similar)
        self._group_lbl.setText(
            f"«{name}» — {len(paths)} {_plural_files(len(paths))} {word}"
            f" · эталон: {os.path.basename(ref)}"
        )
        photos, sections = self._group_feed(paths, similar)
        self._grid_model.setPhotos(photos)
        self._grid_model.setSections(sections)
        self._sync_grid_selection()
        self._grid.setVisible(True)
        self._members_empty.setVisible(False)
        # фокус не переводим: стрелки ↑/↓ должны листать список групп, который
        # пользователь только что выбрал (фокус в сетку — по клику или Tab)
        current = self._grid.currentIndex()
        is_photo = bool(current.isValid()) and current.data(PhotoListModel.RowKindRole) == ROW_PHOTO
        self._open_btn.setEnabled(is_photo)
        self._compare_btn.setEnabled(is_photo)

    def _sync_grid_selection(self):
        self._grid_syncing = True
        try:
            sel = self._grid.selectionModel()
            sel.clearSelection()
            for row in range(self._grid_model.rowCount()):
                index = self._grid_model.index(row, 0)
                if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                    continue
                if self._grid_model.data(index, PhotoListModel.PathRole) in self._checked:
                    sel.select(
                        index,
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
        finally:
            self._grid_syncing = False

    def _on_grid_selection_changed(self, _selected, _deselected):
        if self._grid_syncing:
            return
        visible: set[str] = set()
        marked: set[str] = set()
        sel = self._grid.selectionModel()
        for row in range(self._grid_model.rowCount()):
            index = self._grid_model.index(row, 0)
            if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                continue
            path = self._grid_model.data(index, PhotoListModel.PathRole)
            visible.add(path)
            if sel.isSelected(index):
                marked.add(path)
        self._checked = (self._checked - visible) | marked
        self._update_delete_btn()

    def _on_grid_current_changed(self, current, _prev):
        is_photo = (
            current is not None
            and current.isValid()
            and current.data(PhotoListModel.RowKindRole) == ROW_PHOTO
        )
        self._open_btn.setEnabled(is_photo)
        self._compare_btn.setEnabled(is_photo)

    def _group_photo_paths(self) -> list[str]:
        """Пути фото текущей группы в порядке сетки."""
        paths: list[str] = []
        for row in range(self._grid_model.rowCount()):
            index = self._grid_model.index(row, 0)
            if self._grid_model.data(index, PhotoListModel.RowKindRole) != ROW_PHOTO:
                continue
            p = self._grid_model.data(index, PhotoListModel.PathRole)
            if p:
                paths.append(p)
        return paths

    def _update_pair_navigation(self):
        """Доступность стрелок «предыдущая/следующая пара» по позиции в дереве."""
        tree = self._active_groups_tree()
        item = tree.currentItem()
        row = tree.indexFromItem(item).row() if item is not None else -1
        count = tree.topLevelItemCount()
        self._viewer.set_pair_navigation(row > 0, 0 <= row < count - 1)

    def _on_grid_open(self):
        """Двойной клик по карточке: просмотр фото группы."""
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not path:
            return
        paths = self._group_photo_paths()
        if path not in paths:
            paths = [path]
        reference = self._reference_of(paths, self._tabs.currentIndex() == 1)
        similarity = self._pair_pct(reference, path)
        self._viewer.show_photos(paths, paths.index(path), reference, similarity)
        self._stack.setCurrentIndex(1)
        self._update_pair_navigation()
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        for i in range(self._header_layout.count()):
            item = self._header_layout.itemAt(i)
            if item.widget():
                item.widget().hide()
        self._viewer.setFocus()

    def _open_group_row(self, row: int) -> bool:
        """Открыть пару из строки дерева; True, если переход состоялся."""
        tree = self._active_groups_tree()
        if not (0 <= row < tree.topLevelItemCount()):
            return False
        tree.setCurrentItem(tree.topLevelItem(row))
        paths = self._group_photo_paths()
        if len(paths) < 2:
            return False
        similar = self._tabs.currentIndex() == 1
        reference = self._reference_of(paths, similar)
        current = paths[1] if paths[0] == reference and len(paths) > 1 else paths[0]
        similarity = self._pair_pct(reference, current)
        self._viewer.show_photos(paths, max(0, paths.index(current)), reference, similarity)
        self._update_pair_navigation()
        return True

    def _open_adjacent_group(self, delta: int):
        """Перейти к следующей/предыдущей паре дубликатов прямо из просмотра."""
        tree = self._active_groups_tree()
        item = tree.currentItem()
        row = tree.indexFromItem(item).row() if item is not None else -1
        self._open_group_row(row + delta)

    def _close_viewer(self):
        self._stack.setCurrentIndex(0)
        for i in range(self._header_layout.count()):
            item = self._header_layout.itemAt(i)
            if item.widget():
                item.widget().show()
        self._header_layout.setContentsMargins(0, 0, 0, 0)
        self._grid.setFocus()

    def _show_current_in_folder(self):
        """Кнопка «Показать в папке»: выделить текущее фото в проводнике."""
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if path:
            self._selected_path = path
            self._show_in_folder()

    def _on_group_context_menu(self, tree, pos):
        item = tree.itemAt(pos)
        if item is None:
            return
        paths = item.data(0, _ROLE_PATH)
        if not paths:
            return
        first = paths[0] if isinstance(paths, (tuple, list)) else paths
        folder = os.path.dirname(os.path.normpath(first))
        
        menu = ContextMenuFactory.create_duplicates_group_menu(
            self,
            folder_path=folder,
            on_open_in_explorer=lambda: _open_in_explorer(folder),
            on_show_in_library=lambda: self._show_in_library(folder),
        )
        _safe_exec(menu, tree.viewport().mapToGlobal(pos))

    def _show_in_library(self, folder: str):
        """Переход к папке в основной библиотеке."""
        if folder:
            self.folderRequested.emit(folder)
        else:
            self.backRequested.emit()

    def _on_grid_context_menu(self, pos):
        # Ensure selection on right-click
        ensure_selection_on_right_click(
            self._grid,
            pos,
            self._grid.indexAt,
            self._grid.selectionModel(),
        )
        
        index = self._grid.indexAt(pos)
        if not index.isValid() or self._grid_model.kindAt(index.row()) != ROW_PHOTO:
            return
        
        path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not path:
            return
        
        menu = ContextMenuFactory.create_duplicates_grid_menu(
            self,
            file_path=path,
            on_open=lambda: self._show_in_folder(),
            on_show_in_explorer=lambda: _open_in_explorer(path),
            on_compare=self._open_compare_dialog,
            on_tags=lambda: self._open_tags_dialog(path),
            on_move=self._move_selected_to_folder,
            on_delete=lambda: self._delete_checked(),
            on_rating=lambda stars: self._rate_path(stars, path),
        )
        _safe_exec(menu, self._grid.viewport().mapToGlobal(pos))

    def _rate_path(self, stars: int, path: str | None = None):
        if path is None:
            index = self._grid.currentIndex()
            if not index.isValid():
                return
            path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not path:
            return
        self.catalog.set_rating(path, stars)
        self._rebuild_feed()
        self._update_views()

    def _open_tags_dialog(self, path: str):
        """Open tags dialog for a specific file."""
        dlg = TagsDialog(self.catalog, [path], self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply()

    def _open_compare_dialog(self):
        index = self._grid.currentIndex()
        if not index.isValid():
            return
        selected_path = self._grid_model.data(index, PhotoListModel.PathRole)
        if not selected_path:
            return

        tree = self._active_groups_tree()
        item = tree.currentItem()
        paths = list(item.data(0, _ROLE_PATH)) if item is not None else []
        if not paths:
            return

        ref_path = self._reference_of(paths)
        similarity = self._pair_pct(ref_path, selected_path) if self._tabs.currentIndex() == 1 else None

        inliers = None
        dlg = ImageCompareDialog(
            ref_path, selected_path, None, self, inliers=inliers, similarity=similarity
        )
        dlg.exec()

    def _on_thumb_requested(self, path: str, existing: str, size: int):
        info = self._info.get(path, {})
        mtime = info.get("mtime", 0)
        from app.imaging import is_video

        preview_pct = None
        if is_video(path):
            # процент кадра видео берём из настроек (общий для всего приложения)
            preview_pct = max(0, min(100, as_int(settings().value("video/preview_pct", 10), 10)))
        dest = thumb_dest_for(self.thumbs_dir, path, mtime, size, preview_pct=preview_pct)
        if existing == dest and os.path.exists(dest):
            self._grid_model.setThumb(path, dest, 0, 0, "")
            return
        if existing and existing != dest and os.path.exists(existing):
            pm = QPixmap(existing)
            if not pm.isNull() and max(pm.width(), pm.height()) >= size:
                self._grid_model.setThumb(path, existing, 0, 0, "")
                return
        # пул, а не поток на каждую миниатюру: группа из тысяч фото не должна
        # порождать тысячи потоков
        self._thumb_pool.submit(self._gen_thumb, path, mtime, dest, size, preview_pct)

    def _gen_thumb(self, path: str, mtime: int, dest: str, size: int, preview_pct=None):
        width = height = 0
        exif_dt: str | None = ""
        ok = False
        try:
            if not os.path.exists(dest):
                os.makedirs(self.thumbs_dir, exist_ok=True)
                from app.imaging import is_video

                if is_video(path) and preview_pct is not None:
                    from app.workers import Worker

                    width, height, _duration = Worker._video_thumb(path, dest, size, preview_pct)
                    exif_dt = ""
                else:
                    width, height, exif_dt = process_image(path, dest, size)
            ok = os.path.exists(dest)
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            ok = False
        self._thumbReady.emit(path, dest if ok else "", width, height, exif_dt or "")

    def _mark_all_in_group(self):
        tree = self._active_groups_tree()
        item = tree.currentItem()
        if item is None:
            return
        paths = list(item.data(0, _ROLE_PATH))
        ref = self._reference_of(paths)
        # эталон не отмечаем: удалить сразу все копии почти никогда не нужно.
        # Кнопка задаёт отметку всей группы, а не добавляет к прежним:
        # иначе ранее отмеченный эталон оставался бы выбранным.
        self._checked.clear()
        self._checked.update(p for p in paths if p in self._info and p != ref)
        self._sync_grid_selection()
        self._update_delete_btn()

    def _unmark_all(self):
        self._checked.clear()
        self._sync_grid_selection()
        self._update_delete_btn()

    def _update_delete_btn(self):
        n = len(self._checked)
        self._del_btn.setText(f"В Корзину ({n})")
        self._del_btn.setEnabled(n > 0 and not self.searching)

    def _current_group_paths(self) -> set[str]:
        item = self._active_groups_tree().currentItem()
        return set(item.data(0, _ROLE_PATH)) if item is not None else set()

    def _delete_paths_from_viewer(self, paths: list[str]):
        """Удалить фото из сравнения и остаться в просмотрщике.

        После удаления показываем эталон и следующий дубликат из той же
        группы, а не перескакиваем в следующую группу.
        """
        if self.searching:
            return
        # запоминаем состав группы и её строку ДО удаления: после перестройки
        # дерева текущим может стать уже другой узел
        group_paths = self._group_photo_paths() or list(self._viewer._paths)
        old_reference = self._viewer._reference
        _tree = self._active_groups_tree()
        _item = _tree.currentItem()
        old_row = _tree.indexFromItem(_item).row() if _item is not None else -1
        deleted = set(paths or [])
        allowed = self._current_group_paths()
        self._checked = deleted & allowed
        if not self._checked:
            return
        self._delete_checked(confirm=False)
        if self._stack.currentIndex() != 1:
            return  # удаление не состоялось — вьюер и так закрыт

        remaining = [p for p in group_paths if os.path.isfile(p)]
        if len(remaining) < 2:
            # группа исчерпана: вместо закрытия просмотра переходим на
            # следующую пару (она оказалась на месте удалённой строки)
            if self._open_group_row(old_row) or self._open_group_row(max(0, old_row - 1)):
                return
            self._close_viewer()
            return
        similar = self._tabs.currentIndex() == 1
        reference = old_reference if old_reference in remaining else self._reference_of(remaining, similar)
        # следующий по порядку дубликат после удалённого (по кругу)
        next_dup = None
        removed_path = next(iter(deleted), None)
        if removed_path in group_paths:
            i = group_paths.index(removed_path)
            for cand in group_paths[i + 1:] + group_paths[:i]:
                if cand in remaining and cand != reference:
                    next_dup = cand
                    break
        if next_dup is None:
            next_dup = next((p for p in remaining if p != reference), None)
        idx = remaining.index(next_dup) if next_dup else (1 if remaining[0] == reference else 0)
        similarity = self._pair_pct(reference, remaining[idx])
        self._viewer.show_photos(remaining, idx, reference, similarity)
        self._update_pair_navigation()

    def _delete_checked(self, paths: list[str] | None = None, confirm: bool = True):
        # страховка: удаляем только фото из выбранной группы
        # Точные копии могут одновременно присутствовать и в «Похожих».
        # Удалённые в предыдущем проходе пути больше не трогаем, даже если
        # они остались в другой вкладке кэша.
        gone_already = set(self.deleted_paths)
        if paths is None:
            paths = sorted(self._checked & self._current_group_paths())
        else:
            paths = sorted(set(paths) & self._current_group_paths())
        paths = [p for p in paths if p not in gone_already and os.path.isfile(p)]
        if not paths:
            return
        if confirm:
            answer = QMessageBox.question(
                self, t('ui_25185c0ec724', "Удаление дубликатов"),
                f"Отправить в Корзину {len(paths)} {_plural_files(len(paths))} "
                f"из выбранной группы?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        succeeded, failed = move_to_recycle_bin(paths)
        if succeeded:
            try:
                for thumb in self.catalog.remove_photos(succeeded):
                    if thumb and os.path.exists(thumb):
                        try:
                            os.remove(thumb)
                        except OSError:
                            pass
                self.catalog.drop_hash_cache(succeeded)
            except Exception:
                # Файлы уже в корзине, но запись в БД не удалась.
                # Следующий скан очистит «призрачные» строки.
                logger.debug("remove_photos/drop_hash_cache failed for %d files", len(succeeded), exc_info=True)
            self.deleted_paths.extend(succeeded)
            gone = set(succeeded)
            for p in gone:
                self._info.pop(p, None)
            self._checked -= gone
            for attr in ("exact_groups", "similar_groups", "_all_similar"):
                setattr(self, attr, self._filter_groups(getattr(self, attr), gone))
            # Полная перекластеризация и перестройка дерева из 70 тыс. групп
            # занимали минуту в UI-потоке. Удаляем только затронутые узлы.
            for tree in (self._groups_exact, self._groups_similar):
                self._prune_tree(tree, gone)
            self._update_views()
            self._rebuild_feed()
            self._update_delete_btn()
            if self._searched_once:
                # запись 196 тыс. строк кэша уносим в фон, чтобы удаление
                # одного файла не блокировало интерфейс
                self._save_cache_async()
        if failed:
            QMessageBox.warning(self, t('ui_25185c0ec724', "Удаление дубликатов"), f"Не удалось удалить: {len(failed)}")
        self.photosDeleted.emit(list(succeeded or []))

    def _move_selected_to_folder(self):
        paths = sorted(self._checked & self._current_group_paths())
        if not paths:
            # если ничего не отмечено — пробуем текущий выбранный путь
            if self._selected_path:
                paths = [self._selected_path]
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
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        if not moves:
            return
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
        except Exception:
            # Файлы уже перемещены на диск, но каталог не обновился.
            # Следующий скан приведёт их в соответствие.
            logger.debug("move_photos failed for %d moves", len(moves), exc_info=True)
        gone = {s for s, _ in moves}
        for p in gone:
            self._info.pop(p, None)
        self._checked -= gone
        self.exact_groups = self._filter_groups(self.exact_groups, gone)
        self.similar_groups = self._filter_groups(self.similar_groups, gone)
        self._rebuild_groups()
        self.photosDeleted.emit([d for _, d in moves])

    @staticmethod
    def _filter_groups(groups: list[list[str]], gone: set[str]) -> list[list[str]]:
        out = []
        for g in groups:
            rest = [p for p in g if p not in gone]
            if len(rest) >= 2:
                out.append(rest)
        return out

    # ------------------------------------------------- дроп карточек на ленту
    def _on_feed_drop(self, paths: list[str], target_folder: str):
        """Дроп карточек на ленту: переместить файлы в папку секции.

        Физический перенос на диске + обновление каталога + переписывание
        путей во всех структурах страницы, после чего лента перерисовывается
        и карточка «переезжает» в другую секцию-папку.
        """
        target = os.path.normpath(target_folder)
        # тянем только файлы каталога (drag из ленты); внешние дропы игнорируем
        wanted = [p for p in paths if p in self._info]
        if not wanted:
            return
        moves: list[tuple[str, str]] = []
        failed = 0
        for src in wanted:
            src_p = Path(src)
            if not src_p.exists() or not src_p.is_file():
                continue
            if os.path.normpath(str(src_p.parent)) == target:
                continue  # файл уже в этой папке/секции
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
            QMessageBox.warning(self, t('ui_3c79fb960320', "Перемещение"), f"Не удалось переместить: {failed}")
        if not moves:
            return
        try:
            for _old, thumb in self.catalog.move_photos(moves):
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
        except Exception:
            # Файлы уже перемещены на диск, но каталог не обновился.
            # Следующий скан приведёт их в соответствие.
            logger.debug("move_photos failed for %d moves", len(moves), exc_info=True)
        self._rewrite_group_paths(dict(moves))
        if self._searched_once:
            # подпись области изменилась (файлы переехали) — кэш пересчитаем
            self._save_signature = None
            self._save_cache()
        self._rebuild_groups()
        self.photosDeleted.emit([d for _, d in moves])

    def _rewrite_group_paths(self, mapping: dict[str, str]) -> None:
        """После перемещения файлов обновить пути во всех структурах страницы.

        ``mapping`` — {старый_путь: новый_путь}. Дубликаты остаются дубликатами:
        карточка не исчезает из групп, а меняет папку внутри секций ленты.
        """
        if not mapping:
            return

        def rw(groups: list[list[str]]) -> list[list[str]]:
            return [[mapping.get(p, p) for p in g] for g in groups]

        self.exact_groups = rw(self.exact_groups)
        self._all_similar = rw(self._all_similar)
        self.similar_groups = rw(self.similar_groups)
        if self._cache_scores:
            self._cache_scores = {
                mapping.get(k, k): v for k, v in self._cache_scores.items()
            }
        self._checked = {mapping.get(p, p) for p in self._checked}
        for old in mapping:
            self._info.pop(old, None)
        # метаданные по новым путям (folder — новая секция ленты)
        self._ensure_info([list(mapping.values())])

    # ------------------------------------------------------- перегруппировка
    def _on_regroup(self, paths: list[str], target_paths: list[str]):
        """Дроп карточки на группу в дереве «Похожие»: перенести файлы туда.

        Работает по мастер-списку ``_all_similar``: из прочих групп файлы
        убираются (группы из <2 файлов растворяются), в целевую добавляются.
        """
        moved = [p for p in paths if p in self._info]
        if not moved or not target_paths:
            return
        moved_set = set(moved)
        tset = frozenset(target_paths)
        groups = [list(g) for g in self._all_similar]
        target_idx = next(
            (i for i, g in enumerate(groups) if frozenset(g) == tset), None
        )
        if target_idx is None:
            # целевой группы нет в мастер-списке (перегруппировка не определена)
            return
        changed = False
        for i, g in enumerate(groups):
            if i == target_idx:
                continue
            rest = [p for p in g if p not in moved_set]
            if len(rest) != len(g):
                changed = True
                groups[i] = rest if len(rest) >= 2 else []
        if moved_set & set(groups[target_idx]):
            pass  # уже в этой группе — добавление не изменит состав
        else:
            changed = True
            groups[target_idx] = list(dict.fromkeys(list(groups[target_idx]) + moved))
        if not changed:
            return
        self._all_similar = [g for g in groups if len(g) >= 2]
        # проценты перемещённых файлов больше не относятся к новой группе
        # (пара «эталон—файл» для неё не считалась) — сбрасываем
        for p in moved:
            self._cache_scores.pop(p, None)
        self._recluster()
        if self._searched_once:
            self._save_cache()

    def _show_in_folder(self):
        if self._selected_path:
            if os.name == "nt":
                subprocess.Popen(
                    ["explorer.exe", "/select,", os.path.normpath(self._selected_path)],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(os.path.normpath(self._selected_path))])

    @staticmethod
    def _show_folder_in_explorer(path: str):
        if os.name == "nt":
            subprocess.Popen(
                ["explorer.exe", os.path.normpath(path)],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            subprocess.Popen(["xdg-open", os.path.normpath(path)])
