"""Настройка RAM-бюджета миниатюр (T4.5)."""

from pathlib import Path

import pytest
from app.main_window import MainWindow
from app.models import PhotoListModel
from app.thumbnail_cache import MAX_BUDGET_MB, MIN_BUDGET_MB
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QMessageBox, QSpinBox

_APP = None


@pytest.fixture(autouse=True)
def _qapp():
    global _APP
    if QApplication.instance() is None:
        _APP = QApplication([])


def test_model_respects_and_clamps_budget(tmp_path: Path):
    model = PhotoListModel(str(tmp_path), budget_mb=300)
    assert model.thumb_cache.budget_bytes == 300 * 1024 * 1024
    model = PhotoListModel(str(tmp_path), budget_mb=9999)
    assert model.thumb_cache.budget_bytes == MAX_BUDGET_MB * 1024 * 1024
    model = PhotoListModel(str(tmp_path), budget_mb=1)
    assert model.thumb_cache.budget_bytes == MIN_BUDGET_MB * 1024 * 1024


def test_ram_budget_presets_and_custom(tmp_path: Path, monkeypatch):
    """Четыре предустановки и пятое поле ручного ввода в МБ."""
    win = MainWindow(tmp_path / "data")
    try:
        def fake_exec(dialog):
            combo = dialog.findChild(QComboBox, "thumbRamPresets")
            spin = dialog.findChild(QSpinBox, "thumbRamBudget")
            assert combo is not None and spin is not None
            assert [combo.itemData(i) for i in range(combo.count())] == [1024, 2048, 3072, 4096, 0]
            combo.setCurrentIndex(1)  # 2048 МБ
            assert spin.value() == 2048
            combo.setCurrentIndex(4)  # своё значение
            spin.setValue(3333)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", fake_exec)
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
        win.settings.setValue("data_dir", str(Path.home() / ".photodesk"))
        win._open_settings()
        assert int(win.settings.value("thumbs/ram_budget_mb")) == 3333
        assert win.model.thumb_cache.budget_bytes == 3333 * 1024 * 1024
    finally:
        win.close()


def test_settings_dialog_applies_budget(tmp_path: Path, monkeypatch):
    win = MainWindow(tmp_path / "data")
    try:
        def fake_exec(dialog):
            spin = dialog.findChild(QSpinBox, "thumbRamBudget")
            assert spin is not None
            spin.setValue(321)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", fake_exec)
        # static QMessageBox.information вызывает нативный exec(), который
        # ловит модальный цикл; в тесте диалог не нужен
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
        win.settings.setValue("data_dir", str(Path.home() / ".photodesk"))
        win._open_settings()
        assert int(win.settings.value("thumbs/ram_budget_mb")) == 321
        assert win.model.thumb_cache.budget_bytes == 321 * 1024 * 1024
        assert "321" in win._cache_info_label.text()
    finally:
        win.close()
