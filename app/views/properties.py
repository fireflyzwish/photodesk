"""Диалог свойств выбранных фото."""

from __future__ import annotations

import os

from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from app import theme
from app.i18n import t
from app.imaging import format_exif_dt, human_size, mtime_str
from app.ui.context_menus import _open_in_explorer


def _row(title: str, value: str) -> QLabel:
    label = QLabel(f"<b>{title}</b> {value}")
    label.setTextFormat(Qt.TextFormat.RichText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


from PySide6.QtCore import Qt, QTimer  # noqa: E402


class PropertiesDialog(QDialog):
    def __init__(self, catalog, paths: list[str], parent=None):
        super().__init__(parent)
        self._paths = list(paths)
        self.setWindowTitle(t("properties", "Свойства"))
        self.resize(620, 340)
        self.setStyleSheet(theme.build_dialog_qss())
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        if len(paths) > 1:
            root.addWidget(_row(t("prop_selected", "Выбрано файлов: {}").format(len(paths)), ""))
        path = paths[0] if paths else ""
        root.addWidget(_row(t("prop_path", "Путь:"), path or "—"))
        if path:
            root.addWidget(_row(t("prop_folder", "Папка:"), os.path.dirname(path)))
            try:
                stat = os.stat(path)
                size = human_size(stat.st_size)
                modified = format_exif_dt("") or mtime_str(stat.st_mtime)
            except OSError:
                size = modified = "—"
            dim = QImageReader(path).size()
            resolution = f"{dim.width()}×{dim.height()}" if dim.isValid() else "—"
            rating = catalog.rating_for_photo(path)
            tags = ", ".join(catalog.tags_for_photo(path))
        else:
            size = modified = resolution = "—"
            rating = 0
            tags = ""
        root.addWidget(_row(t("prop_size", "Размер:"), size))
        root.addWidget(_row(t("prop_resolution", "Разрешение:"), resolution))
        root.addWidget(_row(t("prop_modified", "Изменён:"), modified))
        root.addWidget(_row(t("prop_rating", "Оценка:"),
                            f"{rating} / 10" if rating else t("prop_no_rating", "без оценки")))
        root.addWidget(_row(t("prop_tags", "Теги:"), tags or "—"))
        root.addStretch(1)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        if path:
            copy_btn = QPushButton(t("copy_path", "Копировать путь"))

            def _copy_path(btn=copy_btn, p=path):
                QApplication.clipboard().setText(p)
                btn.setText(t("copy_path_done", "Скопировано ✓"))
                # контекст = диалог: после закрытия ok=False, колбэк не сработает
                QTimer.singleShot(1800, self, lambda: btn.setText(t("copy_path", "Копировать путь")))

            copy_btn.clicked.connect(_copy_path)
            buttons.addWidget(copy_btn)
            open_folder_btn = QPushButton(t("open_folder", "Открыть папку"))
            open_folder_btn.clicked.connect(lambda p=path: _open_in_explorer(os.path.dirname(p)))
            buttons.addWidget(open_folder_btn)
        close = QPushButton(t("close", "Закрыть"))
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
