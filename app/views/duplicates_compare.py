"""Compare/inline viewer widgets for the duplicates page.

Extracted from app.views.duplicates without behaviour changes. The old module
re-exports these names, so existing tests and imports keep working.
"""

from __future__ import annotations

import html
import logging
import os

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal
from PySide6.QtGui import QImageReader, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app import theme
from app.hashing import similarity_pct
from app.i18n import t
from app.imaging import human_size
from app.views.photo_view import PhotoGraphicsView

logger = logging.getLogger(__name__)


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
        splitter.addWidget(self._create_image_panel(t("reference_photo", "Эталонное фото"), self.ref_path))
        splitter.addWidget(self._create_image_panel(t("selected_duplicate", "Выбранный дубликат"), self.dup_path))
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
                parts.append(f"<b>{t("similarity_label", "Сходство с эталоном:")}</b> {self.similarity:.1f} %")
            details = []
            if self.distance is not None:
                details.append(
                    f"{t("dhash_bits", "dHash: {} бит").format(self.distance)} "
                    f"({similarity_pct(self.distance):.1f} %, с учётом поворотов)"
                )
            if self.inliers:
                details.append(t("orb_inliers", "ключевых точек ORB + RANSAC: {}").format(self.inliers))
            if details:
                parts.append(f"<b>{t("methods", "Способы:")}</b> " + "  ".join(details))
            stats_text = "<br>".join(parts)
        else:
            stats_text = f"<b>{t("dup_exact", "Точные дубликаты")}</b> ({t("exact_dup_note", "SHA-256 совпадает на 100%")})"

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
            img_lbl.setText(t("photo_loading_failed", "Не удалось загрузить фото"))
            dim_str = "—"
        layout.addWidget(img_lbl, 1)

        try:
            size_str = human_size(os.path.getsize(path))
        except OSError:
            size_str = "—"

        meta_text = f"<b>{t("file_label", "Файл:")}</b> {os.path.basename(path)}<br><b>{t("size_label", "Размер:")}</b> {size_str}  <b>{t("resolution_label", "Разрешение:")}</b> {dim_str}"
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

    def __init__(self, title: str, parent=None, reference: bool | None = None):
        super().__init__(parent)
        self.path: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(4)
        is_reference = (
            title.startswith(("Эталон", "Reference"))
            if reference is None else reference
        )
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
        for key, label in (("normal", t("view_normal_short", "Обычный")), ("compare", t("view_compare_short", "С эталоном"))):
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
            self._strip.stepRequested.connect(self._step)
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
        self._ref_panel = _ComparePanel(t("reference_photo", "Эталонное фото"), reference=True)
        self._dup_panel = _ComparePanel(t("selected_duplicate", "Выбранный дубликат"), reference=False)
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
            f"{self._pos + 1} {t("of_label", "из")} {len(self._paths)} &nbsp;·&nbsp; {size_str}"
        )
        if not ok:
            text += f" &nbsp;·&nbsp; {t("cannot_load", "не удалось загрузить")}"
        self._title.setText(text)
        self._prev.setEnabled(self._pos > 0)
        self._next.setEnabled(self._pos < len(self._paths) - 1)
