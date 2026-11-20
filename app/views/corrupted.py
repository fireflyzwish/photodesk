import logging
import os
import threading

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.fsutil import move_to_recycle_bin
from app.qt_limits import clamp_int32

logger = logging.getLogger(__name__)



class _ScanThread(QThread):
    progress = Signal(int, int)
    found = Signal(str)

    def __init__(self, source, total: int):
        super().__init__()
        self._source = source  # callable -> итератор путей (потоково, без списка в памяти)
        self._total = total
        self._stop = threading.Event()
        self._pause = threading.Event()

    def stop(self):
        self._stop.set()
        self._pause.set()  # разблокировать, если на паузе

    def pause(self):
        self._pause.clear()

    def resume(self):
        self._pause.set()

    def run(self):
        from PIL import Image

        total = self._total
        done = 0
        self._pause.set()
        for p in self._source():
            if self._stop.is_set():
                break
            self._pause.wait()
            if self._stop.is_set():
                break
            bad = False
            try:
                with Image.open(p) as im:
                    im.load()
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                bad = True
            if bad:
                self.found.emit(p)
            done += 1
            if done % 100 == 0 or done == total:
                self.progress.emit(clamp_int32(done), clamp_int32(total))
        # QThread.finished эмитируется автоматически после возврата из run()


class CorruptedPhotosPage(QWidget):
    backRequested = Signal()
    photosDeleted = Signal(list)   # в Корзину
    photosUnindexed = Signal(list)  # убраны из базы, файлы остались на диске

    def __init__(self, catalog, thumbs_dir, parent=None):
        super().__init__(parent)
        self.catalog = catalog
        self.thumbs_dir = thumbs_dir
        self._thread = None
        self._total = 0
        self._stopped = False

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        self._back_btn = QPushButton("← Назад к фото")
        header.addWidget(self._back_btn)
        title = QLabel("Поиск испорченных фото")
        title.setObjectName("panelHeader")
        header.addWidget(title)
        header.addStretch(1)
        root.addLayout(header)

        self._status = QLabel("Подготовка списка файлов…")
        root.addWidget(self._status)
        self._bar = QProgressBar()
        self._bar.setRange(0, 1)
        root.addWidget(self._bar)
        self._list = QListWidget()
        self._list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list.customContextMenuRequested.connect(self._on_context_menu)
        root.addWidget(self._list, 1)

        row = QHBoxLayout()
        self._scan_btn = QPushButton("Сканировать")
        self._pause_btn = QPushButton("Пауза")
        self._stop_btn = QPushButton("Стоп")
        self._del_btn = QPushButton("Удалить выбранные")
        self._retry_btn = QPushButton("Повторить проверку выбранных")
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        row.addWidget(self._scan_btn)
        row.addWidget(self._pause_btn)
        row.addWidget(self._stop_btn)
        row.addWidget(self._del_btn)
        row.addWidget(self._retry_btn)
        row.addStretch(1)
        root.addLayout(row)

        self._back_btn.clicked.connect(self.backRequested.emit)
        self._scan_btn.clicked.connect(self._start_scan)
        self._pause_btn.clicked.connect(self._toggle_pause)
        self._stop_btn.clicked.connect(self._stop_scan)
        self._del_btn.clicked.connect(self._delete_selected)
        self._retry_btn.clicked.connect(self._retry_selected)

        # только изображения: видео и документы PIL не открывает, и они дали бы
        # ложные «испорченные»; сами пути читаются потоково в фоне, не списком
        try:
            self._total = self.catalog.count_in_scope(None)
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            self._total = 0
        self._status.setText(f"Файлов в базе: {self._total}. Нажмите «Сканировать».")

    def _iter_paths(self):
        for row in self.catalog.search_rows(None):
            yield row[0]

    def _start_scan(self):
        if self._thread is not None and self._thread.isRunning():
            return
        self._thread = None
        self._stopped = False
        self._list.clear()
        self._bar.setRange(0, max(1, clamp_int32(self._total)))
        self._bar.setValue(0)
        self._status.setText("Сканирование…")
        self._thread = _ScanThread(self._iter_paths, self._total)
        self._thread.progress.connect(self._on_progress)
        self._thread.found.connect(self._on_found)
        self._thread.finished.connect(self._on_finished)
        self._scan_btn.setEnabled(False)
        self._pause_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._thread.start()

    def _toggle_pause(self):
        if self._thread is None or not self._thread.isRunning():
            return
        if self._pause_btn.text() == "Пауза":
            self._thread.pause()
            self._pause_btn.setText("Продолжить")
            self._status.setText("На паузе")
        else:
            self._thread.resume()
            self._pause_btn.setText("Пауза")
            self._status.setText("Сканирование…")

    def _stop_scan(self):
        self._stopped = True
        thread = self._thread
        if thread is not None and thread.isRunning():
            thread.stop()
            # ждём реального завершения: иначе поток продолжит читать файлы
            # и эмитить сигналы уже после сброса ссылки/закрытия окна
            if not thread.wait(5000):
                self._status.setText("Останавливается…")
                self._scan_btn.setEnabled(False)
                return
        self._thread = None
        self._reset_controls()
        self._status.setText("Остановлено")

    def shutdown(self):
        """Остановить фоновый скан при закрытии главного окна."""
        thread = self._thread
        self._stopped = True
        if thread is not None and thread.isRunning():
            thread.stop()
            thread.wait(5000)
        self._thread = None

    def _reset_controls(self):
        self._scan_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)
        self._pause_btn.setText("Пауза")

    def _on_context_menu(self, pos):
        item = self._list.itemAt(pos)
        if item is None:
            return
        path = item.text()
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        open_act = menu.addAction("Открыть файл")
        open_folder_act = menu.addAction("Открыть в папке")
        del_act = menu.addAction("Удалить")
        remove_act = menu.addAction("Удалить из базы")
        chosen = menu.exec(self._list.viewport().mapToGlobal(pos))
        if chosen is open_act:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        elif chosen is open_folder_act:
            import subprocess
            if os.name == "nt":
                subprocess.Popen(["explorer.exe", "/select,", os.path.normpath(path)], creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(os.path.normpath(path))])
        elif chosen is del_act:
            from app.fsutil import move_to_recycle_bin
            succeeded, failed = move_to_recycle_bin([path])
            if succeeded:
                for i in range(self._list.count() - 1, -1, -1):
                    if self._list.item(i).text() == path:
                        self._list.takeItem(i)
                try:
                    self.catalog.remove_photos(succeeded)
                except Exception:
                    logger.debug("swallowed exception", exc_info=True)
                    pass
                # иначе главное окно не обновит дерево/счётчики после удаления
                self.photosDeleted.emit(succeeded)
        elif chosen is remove_act:
            try:
                thumbs = self.catalog.remove_photos([path])
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                thumbs = []
            for thumb in thumbs:
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        pass
            for i in range(self._list.count() - 1, -1, -1):
                if self._list.item(i).text() == path:
                    self._list.takeItem(i)
            self.photosUnindexed.emit([path])

    def _on_progress(self, done, total):
        self._bar.setValue(max(0, clamp_int32(done)))
        self._status.setText(f"Проверено {done} из {total}")

    def _on_found(self, path):
        self._list.addItem(QListWidgetItem(path))
        try:
            self.catalog.add_corrupted(path)
        except Exception:
            logger.debug("swallowed exception", exc_info=True)

    def _on_finished(self):
        self._thread = None
        self._reset_controls()
        if self._stopped:
            self._status.setText("Остановлено")
        else:
            self._status.setText(f"Готово. Найдено испорченных: {self._list.count()}")
        self._stopped = False

    def _retry_selected(self):
        from PIL import Image
        items = self._list.selectedItems()
        paths = [it.text() for it in items]
        if not paths:
            return
        fixed = []
        for path in paths:
            bad = False
            try:
                with Image.open(path) as im:
                    im.load()
            except Exception:
                bad = True
            if not bad:
                fixed.append(path)
                try:
                    self.catalog.remove_corrupted(path)
                except Exception:
                    logger.debug("swallowed exception", exc_info=True)
        for path in fixed:
            for i in range(self._list.count() - 1, -1, -1):
                if self._list.item(i).text() == path:
                    self._list.takeItem(i)
        self._status.setText(f"Повторная проверка: исправлено {len(fixed)} из {len(paths)}")

    def _delete_selected(self):
        items = self._list.selectedItems()
        paths = [it.text() for it in items]
        if not paths:
            return
        succeeded, failed = move_to_recycle_bin(paths)
        removed = set(succeeded)
        for i in range(self._list.count() - 1, -1, -1):
            if self._list.item(i).text() in removed:
                self._list.takeItem(i)
        try:
            self.catalog.remove_photos(succeeded)
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            pass
        self.photosDeleted.emit(succeeded)
        self._status.setText(f"Удалено: {len(succeeded)}, не удалось: {len(failed)}")
