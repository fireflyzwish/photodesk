"""Тесты цветов тегов, значков карточек и диалога свойств."""

from pathlib import Path

from app.catalog import Catalog
from app.i18n import get_language, set_language
from app.models import PhotoListModel
from app.ui.context_menus import ContextMenuFactory
from app.views.properties import PropertiesDialog
from app.views.tags import set_custom_tag_colors, tag_color
from PySide6.QtWidgets import QLabel, QMenu


def test_tag_color_roundtrip(tmp_path: Path):
    catalog = Catalog(tmp_path / "c.db")
    name = catalog.add_tag("важное")
    catalog.set_tag_color(name, "#ff5500")
    set_custom_tag_colors(catalog.colors_for_tags([name]))
    assert tag_color(name).name() == "#ff5500"


def test_model_loads_rating_and_tags_from_catalog(tmp_path: Path):
    catalog = Catalog(tmp_path / "c.db")
    path = str(tmp_path / "a.jpg")
    catalog.upsert_photos([{
        "path": path, "folder": str(tmp_path), "name": "a.jpg",
        "size": 1, "mtime": 1,
    }])
    catalog.set_rating(path, 8)
    catalog.add_tag("отпуск")
    catalog.apply_tags([path], add=["отпуск"])

    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.catalog = catalog
    model.setPhotos([{
        "path": path, "folder": str(tmp_path), "name": "a.jpg",
        "size": 1, "mtime": 1,
    }])
    index = model.index(0, 0)
    assert model.data(index, model.RatingRole) == 8
    assert model.data(index, model.TagsRole) == ["отпуск"]

    model.show_rating_badges = False
    model.show_tag_chips = False
    assert model.data(index, model.RatingRole) == 0
    assert model.data(index, model.TagsRole) == []


def test_context_menu_has_properties(qapp):
    previous = get_language()
    set_language("ru")
    try:
        menu = ContextMenuFactory.create_photo_grid_menu(
            None,
            on_open_folder=lambda: None,
            on_tags=lambda: None,
            on_delete=lambda: None,
            on_rename=lambda: None,
            on_properties=lambda: None,
        )
        assert [a.text() for a in menu.actions() if a.text()] [-2] == "Свойства"
    finally:
        set_language(previous)


def test_properties_dialog_shows_rating_and_tags(qapp, tmp_path: Path):
    catalog = Catalog(tmp_path / "c.db")
    path = str(tmp_path / "a.jpg")
    catalog.upsert_photos([{
        "path": path, "folder": str(tmp_path), "name": "a.jpg",
        "size": 1, "mtime": 1,
    }])
    catalog.set_rating(path, 6)
    catalog.add_tag("море")
    catalog.apply_tags([path], add=["море"])
    dlg = PropertiesDialog(catalog, [path])
    text = "\n".join(label.text() for label in dlg.findChildren(QLabel))
    assert "6 / 10" in text
    assert "море" in text


def test_tag_pill_ink_contrast(qapp):
    from app.views.photo_grid import draw_tag_pill, tag_pill_ink
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QFont, QImage, QPainter

    assert tag_pill_ink(QColor("#ffc857")).red() < 50
    assert tag_pill_ink(QColor("#1928b4")).red() > 200

    # Smoke-проверка отрисовки: полупрозрачная пилюля без исключений.
    image = QImage(120, 40, QImage.Format.Format_ARGB32)
    image.fill(QColor("#202020"))
    painter = QPainter(image)
    draw_tag_pill(painter, QRectF(4, 6, 100, 24), "отпуск", QColor("#00a0ff"), QFont())
    painter.end()
    assert not image.isNull()
