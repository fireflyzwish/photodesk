"""Проверки UI пресетов (T2.8)."""

from pathlib import Path

import pytest
from app.models import PhotoListModel
from app.presets import Preset
from app.views import presets_dialog as pd
from app.views.photo_page import PhotoPage
from PySide6.QtWidgets import QApplication

_APP = None


@pytest.fixture(autouse=True)
def _qapp():
    global _APP
    if QApplication.instance() is None:
        _APP = QApplication([])


def test_dialog_creates_lists_applies_and_deletes_preset(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(pd, "presets_dir", lambda: tmp_path)
    dialog = pd.PresetsDialog()
    dialog.name_edit.setText("Мой пресет")
    dialog.rotation_spin.setValue(90)
    dialog.flip_h.setChecked(True)
    dialog.save_btn.click()

    path = tmp_path / "Мой пресет.json"
    assert path.exists()
    saved = Preset.load(path)
    assert (saved.rotation, saved.flip_h) == (90.0, True)
    assert [dialog.list.item(i).text() for i in range(dialog.list.count())] == ["Мой пресет"]

    applied: list[Preset] = []
    dialog.presetApplied.connect(applied.append)
    dialog.apply_btn.click()
    assert len(applied) == 1 and applied[0].name == "Мой пресет"

    dialog.delete_btn.click()
    assert not path.exists()


def test_photo_page_applies_preset_state(tmp_path: Path):
    model = PhotoListModel(str(tmp_path), thumb_size=32)
    photo = {
        "path": str(tmp_path / "a.jpg"),
        "folder": str(tmp_path),
        "name": "a.jpg",
        "size": 1,
        "mtime": 1,
    }
    model.setPhotos([photo])
    page = PhotoPage(model)
    try:
        page.open(0)
        page._apply_preset(Preset("p", rotation=90, flip_h=True, flip_v=False, crop=(1, 2, 3, 4)))
        assert page._rotations[photo["path"]] == 90.0
        assert page._flips[photo["path"]] == (True, False)
        assert page._crops[photo["path"]] == (1, 2, 3, 4)
        assert page._undo_stack is not None
        assert page._undo_stack.state["rotation"] == 90.0
    finally:
        page.close()
