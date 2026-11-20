"""Диалог создания/применения пресетов правок (T2.8)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from app.presets import Preset, presets_dir, safe_preset_name


class PresetsDialog(QDialog):
    """Список пресетов + создание/перезапись + удаление + применение."""

    presetApplied = Signal(object)   # Preset
    presetDeleted = Signal(str)      # имя

    def __init__(self, parent=None, current: Preset | None = None):
        super().__init__(parent)
        self.setWindowTitle("Пресеты правок")
        self.resize(460, 420)
        self._dir: Path = presets_dir()
        self._current = current
        self._presets: list[Preset] = []

        root = QVBoxLayout(self)
        root.addWidget(QLabel("Пресеты (сохранённые правки):"))
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._on_selected)
        root.addWidget(self.list, 1)

        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Название presetа")
        form.addRow("Название:", self.name_edit)
        self.rotation_spin = QDoubleSpinBox()
        self.rotation_spin.setRange(-360.0, 360.0)
        self.rotation_spin.setDecimals(1)
        self.rotation_spin.setSuffix("°")
        form.addRow("Поворот:", self.rotation_spin)
        flips = QHBoxLayout()
        self.flip_h = QCheckBox("Отразить по горизонтали")
        self.flip_v = QCheckBox("Отразить по вертикали")
        flips.addWidget(self.flip_h)
        flips.addWidget(self.flip_v)
        form.addRow("Отражение:", flips)
        self.crop_label = QLabel("Обрезка: не задана")
        form.addRow("", self.crop_label)
        root.addLayout(form)

        actions = QHBoxLayout()
        self.save_btn = QPushButton("Сохранить")
        self.save_btn.clicked.connect(self._save)
        self.delete_btn = QPushButton("Удалить")
        self.delete_btn.clicked.connect(self._delete)
        self.apply_btn = QPushButton("Применить к фото")
        self.apply_btn.clicked.connect(self._apply)
        actions.addWidget(self.save_btn)
        actions.addWidget(self.delete_btn)
        actions.addWidget(self.apply_btn)
        root.addLayout(actions)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        root.addWidget(close)

        self.reload()
        if current is not None:
            self._fill(current)
            self.name_edit.setText(current.name + " (копия)"
                                   if any(p.name == current.name for p in self._presets)
                                   else current.name)

    def reload(self):
        previous = self.name_edit.text()
        self._presets = sorted(
            Preset.list_presets(self._dir), key=lambda p: p.name.lower()
        )
        self.list.clear()
        for preset in self._presets:
            self.list.addItem(preset.name)
        if previous:
            items = self.list.findItems(previous, Qt.MatchFlag.MatchExactly)
            if items:
                self.list.setCurrentItem(items[0])
        elif self._presets:
            self.list.setCurrentRow(0)

    def preset(self) -> Preset | None:
        row = self.list.currentRow()
        if 0 <= row < len(self._presets):
            return self._presets[row]
        return None

    def _fill(self, preset: Preset):
        self.name_edit.setText(preset.name)
        self.rotation_spin.setValue(preset.rotation)
        self.flip_h.setChecked(preset.flip_h)
        self.flip_v.setChecked(preset.flip_v)
        self.crop_label.setText(
            f"Обрезка: {preset.crop}" if preset.crop else "Обрезка: не задана"
        )

    def _on_selected(self, row: int):
        if 0 <= row < len(self._presets):
            self._fill(self._presets[row])

    def _current_preset_from_fields(self) -> Preset:
        selected = self.preset()
        crop = selected.crop if selected is not None else (
            self._current.crop if self._current else None
        )
        return Preset(
            name=safe_preset_name(self.name_edit.text()),
            rotation=self.rotation_spin.value(),
            flip_h=self.flip_h.isChecked(),
            flip_v=self.flip_v.isChecked(),
            crop=crop,
        )

    def _save(self):
        try:
            preset = self._current_preset_from_fields()
        except ValueError as exc:
            QMessageBox.warning(self, "Пресет", str(exc))
            return
        try:
            preset.save(self._dir)
        except OSError as exc:
            QMessageBox.warning(self, "Пресет", f"Не удалось сохранить: {exc}")
            return
        self.reload()
        self._fill(preset)

    def _delete(self):
        preset = self.preset()
        if preset is None:
            return
        path = self._dir / f"{safe_preset_name(preset.name)}.json"
        try:
            path.unlink()
        except OSError as exc:
            QMessageBox.warning(self, "Пресет", f"Не удалось удалить: {exc}")
            return
        self.reload()
        self.presetDeleted.emit(preset.name)

    def _apply(self):
        preset = self.preset()
        if preset is None:
            QMessageBox.information(self, "Пресет", "Выберите пресет.")
            return
        self.presetApplied.emit(preset)
