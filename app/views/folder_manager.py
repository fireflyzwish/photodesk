import logging
import os
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from app import scan_settings, theme
from app.catalog import Catalog
from app.i18n import t

logger = logging.getLogger(__name__)

MODES = (
    ("always", "Сканировать всегда"),
    ("once", "Сканировать один раз"),
    ("off", "Не сканировать"),
)


class FolderManagerDialog(QDialog):
    """Picasa-подобный менеджер папок: режимы сканирования корней."""

    scanSettingsChanged = Signal()   # изменены настройки расписания
    scanRequested = Signal(str)      # новую/включённую папку нужно просканировать

    def __init__(self, catalog: Catalog, parent=None, settings=None):
        super().__init__(parent)
        self.catalog = catalog
        self._settings = settings
        self.setWindowTitle(t('ui_3a4273cfb6ae', "Менеджер папок"))
        self.resize(760, 560)
        self.setMinimumSize(600, 460)
        self.setStyleSheet(theme.build_dialog_qss())

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        info = QLabel(
            t('ui_e988a8e28831', "Папки, отмеченные «Сканировать всегда», обновляются автоматически при запуске и периодически фоном. «Сканировать один раз» — папка просканирована, новые файлы не подхватываются автоматически.")
        )
        info.setWordWrap(True)
        info.setStyleSheet(f"color: {theme.current()['muted']};")
        root.addWidget(info)

        body = QHBoxLayout()
        body.setSpacing(14)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels([t("folder_header", "Папка"), t("mode_header", "Режим"), t("photos_header", "Фото")])
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setRootIsDecorated(False)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.currentItemChanged.connect(self._on_selection_changed)
        body.addWidget(self.tree, 1)

        side = QWidget()
        side_l = QVBoxLayout(side)
        side_l.setContentsMargins(0, 0, 0, 0)
        side_l.setSpacing(8)

        side_l.addWidget(QLabel(t('ui_cc91c1243de9', "Режим сканирования:")))
        self._mode_buttons: dict[str, QRadioButton] = {}
        for mode, label in MODES:
            rb = QRadioButton(t(f"folder_mode_{mode}", label))
            rb.toggled.connect(lambda checked, m=mode: self._on_mode_changed(m, checked))
            side_l.addWidget(rb)
            self._mode_buttons[mode] = rb

        side_l.addSpacing(10)
        add_btn = QPushButton(t('ui_37087e875bbf', "Добавить папку…"))
        add_btn.clicked.connect(self._on_add)
        side_l.addWidget(add_btn)
        self._remove_btn = QPushButton(t('ui_49db26e3d150', "Убрать из базы"))
        self._remove_btn.clicked.connect(self._on_remove)
        self._remove_btn.setEnabled(False)
        side_l.addWidget(self._remove_btn)
        side_l.addStretch(1)

        body.addWidget(side)
        root.addLayout(body, 1)

        if self._settings is not None:
            root.addWidget(self._build_schedule_box())

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        close_btn = QPushButton(t('ui_398c7d4f7b0d', "Готово"))
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)

        self._reload()
        first = self.tree.topLevelItem(0)
        if first is not None:
            self.tree.setCurrentItem(first)

    # ------------------------------------------------------------------ helpers

    def _reload(self, select_path: str | None = None):
        self.tree.blockSignals(True)
        self.tree.clear()
        for root in self.catalog.list_roots():
            mode = root["mode"]
            mode_label = t(f"folder_mode_{mode}", dict(MODES).get(mode, mode))
            photos = self._count_root_photos(root["path"])
            item = QTreeWidgetItem([root["path"], mode_label, str(photos)])
            item.setData(0, int(Qt.ItemDataRole.UserRole), root["path"])
            item.setData(0, int(Qt.ItemDataRole.UserRole) + 1, mode)
            self.tree.addTopLevelItem(item)
            if select_path and root["path"] == select_path:
                self.tree.setCurrentItem(item)
        self.tree.blockSignals(False)
        first = self.tree.topLevelItem(0)
        if self.tree.currentItem() is None and first is not None:
            self.tree.setCurrentItem(first)

    def _count_root_photos(self, path: str) -> int:
        return self.catalog.root_photo_total(path)

    def _selected_root(self) -> str | None:
        item = self.tree.currentItem()
        if item is None:
            return None
        return item.data(0, int(Qt.ItemDataRole.UserRole))

    def _selected_mode(self) -> str | None:
        item = self.tree.currentItem()
        if item is None:
            return None
        return item.data(0, int(Qt.ItemDataRole.UserRole) + 1)

    def _on_selection_changed(self, current, _previous):
        root = self._selected_root()
        mode = self._selected_mode()
        self._remove_btn.setEnabled(root is not None)
        blocked = {b for b in self._mode_buttons.values()}
        for b in blocked:
            b.blockSignals(True)
        if mode in self._mode_buttons:
            self._mode_buttons[mode].setChecked(True)
        for b in blocked:
            b.blockSignals(False)

    # ------------------------------------------------------------------ actions

    def _on_mode_changed(self, mode: str, checked: bool):
        if not checked:
            return
        root = self._selected_root()
        if root is None:
            return
        prev = self._selected_mode()
        self.catalog.set_root_mode(root, mode)
        if mode in ("always", "once") and prev != mode:
            self.scanRequested.emit(root)
        item = self.tree.currentItem()
        if item is not None:
            item.setData(0, int(Qt.ItemDataRole.UserRole) + 1, mode)
            item.setText(1, t(f"folder_mode_{mode}", dict(MODES).get(mode, mode)))
        if mode == "off" and prev != "off":
            answer = QMessageBox.question(
                self,
                t('ui_4a367130141f', "Не сканировать"),
                t('ui_957b62b43cb8', "Убрать файлы этой папки из базы PhotoDesk?\nСами файлы на диске останутся нетронутыми."),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.catalog.delete_root_content(root)
                self._reload(select_path=root)
            else:
                # вернуть предыдущий режим
                back = prev or "always"
                self.catalog.set_root_mode(root, back)
                self._reload(select_path=root)
                for b in self._mode_buttons.values():
                    b.blockSignals(True)
                self._mode_buttons[back].setChecked(True)
                for b in self._mode_buttons.values():
                    b.blockSignals(False)

    def _on_add(self):
        start = str(Path.home())
        current = self._selected_root()
        if current:
            start = current
        folder = QFileDialog.getExistingDirectory(self, t("folder_add", "Добавить папку"), start)
        if not folder:
            return
        folder = os.path.normpath(folder)
        roots = {r["path"] for r in self.catalog.list_roots()}
        if folder in roots:
            QMessageBox.information(self, t('ui_3a4273cfb6ae', "Менеджер папок"), t('ui_60271c153530', "Эта папка уже добавлена."))
            return
        self.catalog.add_root(folder, "always")
        self._reload(select_path=folder)
        self.scanRequested.emit(folder)

    # ----------------------------------------------------------- расписание

    def _build_schedule_box(self) -> QGroupBox:
        cfg = scan_settings.load(self._settings)
        box = QGroupBox(t('ui_3e528955490c', "Автоматическое сканирование (для папок «Сканировать всегда»)"))
        grid = QGridLayout(box)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self._cb_startup = QCheckBox(t('ui_9e490ef73adb', "Сканировать при запуске, с задержкой"))
        self._cb_startup.setChecked(cfg["scan/startup"])
        self._sp_delay = QSpinBox()
        self._sp_delay.setRange(0, 3600)
        self._sp_delay.setSuffix(" с")
        self._sp_delay.setValue(cfg["scan/startup_delay_s"])
        self._sp_delay.setToolTip(t('ui_e1f06b253ac0', "Пауза после открытия окна: приложение успевает загрузиться"))
        grid.addWidget(self._cb_startup, 0, 0)
        grid.addWidget(self._sp_delay, 0, 1)

        self._cb_periodic = QCheckBox(t('ui_90cd3a588d5a', "Повторять каждые"))
        self._cb_periodic.setChecked(cfg["scan/periodic"])
        self._sp_interval = QSpinBox()
        self._sp_interval.setRange(1, 1440)
        self._sp_interval.setSuffix(" мин")
        self._sp_interval.setValue(cfg["scan/interval_min"])
        grid.addWidget(self._cb_periodic, 1, 0)
        grid.addWidget(self._sp_interval, 1, 1)

        full_lbl = QLabel(t('ui_998bf0b89f8e', "Полное сканирование раз в"))
        self._sp_full = QSpinBox()
        self._sp_full.setRange(0, 720)
        self._sp_full.setSuffix(" ч")
        self._sp_full.setSpecialValueText(t("manual_only", "только вручную"))
        self._sp_full.setValue(cfg["scan/full_every_h"])
        grid.addWidget(full_lbl, 2, 0)
        grid.addWidget(self._sp_full, 2, 1)
        grid.setColumnStretch(2, 1)

        hint = QLabel(
            t('ui_214ae8b33e5c', "Быстрое сканирование заходит только в папки, где менялся состав файлов (добавили, удалили, переименовали) — на большой базе оно занимает секунды. Перезапись файла «на месте» без смены имени подхватит только полное сканирование — по расписанию выше.")
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.current()['muted']}; font-size: 11px;")
        grid.addWidget(hint, 3, 0, 1, 3)

        for w in (self._cb_startup, self._cb_periodic):
            w.toggled.connect(self._on_schedule_changed)
        for sp in (self._sp_delay, self._sp_interval, self._sp_full):
            sp.valueChanged.connect(self._on_schedule_changed)
        self._sync_schedule_enabled()
        return box

    def _sync_schedule_enabled(self):
        self._sp_delay.setEnabled(self._cb_startup.isChecked())
        self._sp_interval.setEnabled(self._cb_periodic.isChecked())

    def _on_schedule_changed(self, *_):
        s = self._settings
        s.setValue("scan/startup", self._cb_startup.isChecked())
        s.setValue("scan/startup_delay_s", self._sp_delay.value())
        s.setValue("scan/periodic", self._cb_periodic.isChecked())
        s.setValue("scan/interval_min", self._sp_interval.value())
        s.setValue("scan/full_every_h", self._sp_full.value())
        self._sync_schedule_enabled()
        self.scanSettingsChanged.emit()

    def _on_remove(self):
        root = self._selected_root()
        if root is None:
            return
        answer = QMessageBox.question(
            self,
            t('ui_49db26e3d150', "Убрать из базы"),
            t('ui_70eb01df1a3c', "Убрать папку и её файлы из базы PhotoDesk?\nФайлы на диске останутся нетронутыми."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.catalog.delete_root_content(root)
        self.catalog.remove_root(root)
        self._reload()
