"""Диалог свойств выбранных фото."""

from __future__ import annotations

import os

from PySide6.QtGui import QImageReader
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from app import theme
from app.i18n import t
from app.imaging import format_exif_dt, human_size, mtime_str


def _row(title: str, value: str) -> QLabel:
    label = QLabel(f"<b>{title}</b> {value}")
    label.setTextFormat(Qt.TextFormat.RichText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


from PySide6.QtCore import Qt  # noqa: E402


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
        close = QPushButton(t("close", "Закрыть"))
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        root.addLayout(buttons)
