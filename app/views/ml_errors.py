"""Диалог «Ошибки ML-индексации»: какие файлы пропущены и почему."""

from __future__ import annotations

import os

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from app import theme
from app.i18n import t


class MlErrorsDialog(QDialog):
    """Список файлов, которые не удалось превратить в ML-векторы."""

    def __init__(self, catalog, parent=None):
        super().__init__(parent)
        self._catalog = catalog
        self.setWindowTitle(t("ml_title", "Ошибки ML-индексации"))
        self.setStyleSheet(theme.build_dialog_qss())
        self.resize(900, 520)
        self.setMinimumSize(620, 360)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        rows = catalog.ml_errors()
        muted = f"color: {theme.current()['muted']};"
        self._head = QLabel(t("ml_files_with_errors", "Файлов с ошибками: {}").format(len(rows)))
        root.addWidget(self._head)
        hint = QLabel(
            t("ml_explanation", "Эти файлы пропущены при построении ML-векторов: чаще всего это неподдерживаемый формат (HEIC/RAW) или повреждённый файл.")
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(muted)
        root.addWidget(hint)

        self._table = QTableWidget(0, 2)
        self._table.setHorizontalHeaderLabels([t("ml_file_col", "Файл"), t("ml_reason_col", "Причина")])
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSortingEnabled(True)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            path_item = QTableWidgetItem(row["path"])
            path_item.setToolTip(row["path"])
            reason_item = QTableWidgetItem(row.get("reason") or "")
            reason_item.setToolTip(row.get("reason") or "")
            self._table.setItem(i, 0, path_item)
            self._table.setItem(i, 1, reason_item)
        root.addWidget(self._table, 1)

        btns = QHBoxLayout()
        copy_btn = QPushButton(t("ml_copy", "Копировать список"))
        copy_btn.clicked.connect(self._copy_all)
        btns.addWidget(copy_btn)
        open_btn = QPushButton(t("ml_open_folder", "Открыть папку"))
        open_btn.clicked.connect(self._open_folder)
        btns.addWidget(open_btn)
        btns.addStretch(1)
        clear_btn = QPushButton(t("ml_clear", "Очистить список"))
        clear_btn.clicked.connect(self._clear)
        btns.addWidget(clear_btn)
        close_btn = QPushButton(t("close", "Закрыть"))
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        root.addLayout(btns)

    # ------------------------------------------------------------------
    def _copy_all(self):
        lines = []
        for i in range(self._table.rowCount()):
            path = self._table.item(i, 0).text()
            reason = self._table.item(i, 1).text()
            lines.append(f"{path}\t{reason}")
        QGuiApplication.clipboard().setText("\n".join(lines))

    def _selected_paths(self) -> list[str]:
        rows = {idx.row() for idx in self._table.selectionModel().selectedRows()}
        return [self._table.item(r, 0).text() for r in sorted(rows)]

    def _open_folder(self):
        paths = self._selected_paths()
        if not paths and self._table.rowCount():
            paths = [self._table.item(0, 0).text()]
        if not paths:
            return
        folder = os.path.dirname(paths[0])
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _clear(self):
        self._catalog.clear_ml_errors()
        self._table.setRowCount(0)
        self._head.setText(t("ml_files_with_errors", "Файлов с ошибками: {}").format(0))
