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
    image.fill(QColor("#ffffff"))
    painter = QPainter(image)
    draw_tag_pill(painter, QRectF(4, 6, 100, 24), "отпуск", QColor("#00a0ff"), QFont())
    painter.end()
    # Фон просвечивает через пилюлю: цвет не сплошной, слой реально стекло.
    pixel = QColor(image.pixel(12, 12))
    assert pixel.red() > 80 and pixel.blue() > 150


def test_card_overlay_scope_and_size(tmp_path: Path):
    photo = {
        "path": str(tmp_path / "a.jpg"), "folder": str(tmp_path),
        "name": "a.jpg", "size": 1, "mtime": 1,
        "rating": 6, "tags": "отпуск",
    }
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.catalog = Catalog(tmp_path / "c.db")
    model.show_rating_badges = True
    model.show_tag_chips = True
    model.overlay_modes = {"rating"}
    model.overlay_size = "medium"
    model.setPhotos([photo])
    index = model.index(0, 0)

    model.current_mode = "tree"
    assert model.data(index, model.RatingRole) == 0
    assert model.data(index, model.TagsRole) == []
    model.current_mode = "rating"
    assert model.data(index, model.RatingRole) == 6
    assert model.data(index, model.TagsRole) == ["отпуск"]

    from app.views.photo_grid import overlay_metrics

    large = overlay_metrics("large")
    medium = overlay_metrics("medium")
    assert medium["tag_h"] < large["tag_h"]
    assert medium["rate_h"] < large["rate_h"]


def test_overlay_settings_dialog_options(monkeypatch, qapp, tmp_path: Path):
    from app.i18n import get_language, set_language
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog

    previous = get_language()
    set_language("ru")
    win = MainWindow(tmp_path / "data")
    captured: dict = {}

    def fake_exec(dialog):
        captured["dialog"] = dialog
        dialog.show()
        qapp.processEvents()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    try:
        win._open_settings()
        dlg = captured["dialog"]
        size = dlg.findChild(QComboBox, "cardOverlaySizeCombo")
        assert size is not None
        assert [size.itemData(i) for i in range(size.count())] == ["large", "medium"]
        from app.i18n import t

        checks = {c.text(): c for c in dlg.findChildren(QCheckBox)}
        assert t("show_rating_badges", "Показывать оценку") in checks
        assert t("show_tag_chips", "Показывать теги") in checks
        mode_boxes = {
            key: dlg.findChild(QCheckBox, f"cardOverlayMode_{key}")
            for key in ("list", "tree", "tag", "rating")
        }
        assert all(box is not None for box in mode_boxes.values())
        # по умолчанию (старый scope=all) включены все режимы
        assert all(box.isChecked() for box in mode_boxes.values())
        assert size.currentData() == "large"
    finally:
        win.close()
        set_language(previous)


def test_overlay_modes_support_multiple_selection(tmp_path: Path):
    photo = {
        "path": str(tmp_path / "a.jpg"), "folder": str(tmp_path),
        "name": "a.jpg", "size": 1, "mtime": 1, "rating": 5, "tags": "x",
    }
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.show_rating_badges = True
    model.show_tag_chips = True
    model.overlay_modes = {"tree", "rating"}
    model.setPhotos([photo])
    index = model.index(0, 0)

    model.current_mode = "list"
    assert model.data(index, model.RatingRole) == 0
    for mode in ("tree", "rating"):
        model.current_mode = mode
        assert model.data(index, model.RatingRole) == 5
        assert model.data(index, model.TagsRole) == ["x"]


def test_empty_overlay_modes_hides_everything(tmp_path: Path):
    photo = {
        "path": str(tmp_path / "a.jpg"), "folder": str(tmp_path),
        "name": "a.jpg", "size": 1, "mtime": 1, "rating": 5, "tags": "x",
    }
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.show_rating_badges = True
    model.show_tag_chips = True
    model.overlay_modes = set()
    model.setPhotos([photo])
    index = model.index(0, 0)
    for mode in ("list", "tree", "tag", "rating"):
        model.current_mode = mode
        assert model.data(index, model.RatingRole) == 0
        assert model.data(index, model.TagsRole) == []


def test_settings_dialog_builders_keep_control_names(monkeypatch, qapp, tmp_path: Path):
    """Контракт вынесенных builder'ов: те же objectName и один экземпляр каждого."""
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QSpinBox

    win = MainWindow(tmp_path / "data")
    captured: dict = {}

    def fake_exec(dialog):
        captured["dialog"] = dialog
        dialog.show()
        qapp.processEvents()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    try:
        win._open_settings()
        dlg = captured["dialog"]
        combos = dlg.findChildren(QComboBox)
        names = [c.objectName() for c in combos if c.objectName()]
        assert names.count("startupPageCombo") == 1
        assert names.count("cardOverlaySizeCombo") == 1
        assert len(dlg.findChildren(QCheckBox, "cardOverlayMode_tree")) == 1
        assert len(dlg.findChildren(QSpinBox, "scanDelaySpin")) == 1
    finally:
        win.close()
