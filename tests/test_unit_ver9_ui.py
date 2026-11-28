"""Новые UI-решения ver9: карусель, сравнение, режимы просмотра, ползунок."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402
from app.views.duplicates import DuplicatesPage, ImageCompareDialog  # noqa: E402
from app.views.photo_page import ThumbStrip  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtGui import QIcon, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

app = QApplication.instance() or QApplication([])


def _page(tmp_path):
    return DuplicatesPage(Catalog(tmp_path / "c.db"), str(tmp_path / "thumbs"))


def test_carousel_two_photos_are_centered_and_adjacent():
    strip = ThumbStrip()
    strip.resize(1000, 88)
    strip.show()
    pm = QPixmap(80, 60)
    pm.fill()
    for i in range(2):
        strip.addPhoto(QIcon(pm), f"p{i}")
    app.processEvents()
    x0 = strip._buttons[0].mapTo(strip._scroll.viewport(), strip._buttons[0].rect().topLeft()).x()
    x1 = strip._buttons[1].mapTo(strip._scroll.viewport(), strip._buttons[1].rect().topLeft()).x()
    assert x1 - x0 == 96  # 92 px кнопка + 4 px отступ
    assert x0 > 300  # ряд отцентрирован, а не прижат к левому краю


def test_compare_preserves_portrait_aspect_ratio(tmp_path):
    photo = tmp_path / "portrait.jpg"
    Image.new("RGB", (200, 400), (30, 60, 90)).save(photo)
    dlg = ImageCompareDialog(str(photo), str(photo), None)
    panel = dlg._create_image_panel("Тест", str(photo))
    pix = next(
        (lbl.pixmap() for lbl in panel.findChildren(QLabel)
         if lbl.pixmap() is not None and not lbl.pixmap().isNull()),
        None,
    )
    assert pix is not None
    assert pix.height() > pix.width()


def test_setting_lower_threshold_reruns_search(tmp_path, monkeypatch):
    page = _page(tmp_path)
    calls = []
    monkeypatch.setattr(page, "_start_new_search", lambda: calls.append(True))
    page._searched_once = True
    page._search_threshold = 12
    page._on_threshold_changed(20)  # строже — только рекластеризация
    assert calls == []
    page._on_threshold_changed(6)   # мягче — нужен новый поиск
    page._thr_search_timer.timeout.emit()
    assert calls == [True]


def test_compare_selection_marks_only_duplicate_by_default(tmp_path):
    ref = str(tmp_path / "ref.jpg")
    dup = str(tmp_path / "dup.jpg")
    for p in (ref, dup):
        Path(p).write_bytes(b"x")
    page = _page(tmp_path)
    viewer = page._viewer
    viewer.set_view_mode("compare")
    viewer.show_photos([ref, dup], 1, ref)
    assert viewer._selected_for_delete == {dup}
    assert not viewer._del_ref.isChecked()
    assert viewer._del_dup.isChecked()

    viewer._del_ref.setChecked(True)
    assert viewer._selected_for_delete == {ref, dup}

    emitted = []
    viewer.deleteRequested.connect(emitted.append)
    viewer._request_delete()
    assert emitted == [sorted([ref, dup])]


def test_arrow_keys_navigate_pairs_in_compare_mode():
    from app.coordinators_keys import KeyShortcutsMixin

    class _Page:
        def __init__(self):
            self._stack = type("S", (), {"currentIndex": lambda self: 1})()
            self._viewer = type("V", (), {"_mode": "compare"})()
            self.moves = []

        def _open_adjacent_group(self, delta):
            self.moves.append(delta)

    class _Host(KeyShortcutsMixin):
        def __init__(self, page):
            self._dup_page = page

        def _key_in_editor(self):
            return False

        def _dup_is_active(self):
            return True

    host = _Host(_Page())
    host._key_right()
    host._key_left()
    assert host._dup_page.moves == [1, -1]


def test_view_mode_switch(tmp_path):
    page = _page(tmp_path)
    page.show()
    page._stack.setCurrentIndex(1)
    app.processEvents()
    page._viewer.set_view_mode("compare")
    assert page._viewer._mode == "compare"
    assert page._viewer._compare.isVisible()
    assert page._viewer._prev_pair.isVisible()
    page._viewer.set_view_mode("normal")
    assert page._viewer._view.isVisible()
