"""Новые UI-решения ver9: карусель, сравнение, режимы просмотра, ползунок."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402
from app.views.duplicates import DuplicatesPage, ImageCompareDialog, InlineViewer  # noqa: E402
from app.views.photo_page import ThumbStrip  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import QPointF, QRectF, Qt  # noqa: E402
from PySide6.QtGui import QIcon, QPixmap  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QLabel,
    QWidget,
)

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


def test_compare_panels_have_delete_button_and_info(tmp_path):
    ref = tmp_path / "ref.jpg"
    dup = tmp_path / "dup.jpg"
    Image.new("RGB", (200, 100), (30, 60, 90)).save(ref)
    Image.new("RGB", (100, 200), (90, 60, 30)).save(dup)
    page = _page(tmp_path)
    viewer = page._viewer
    viewer.set_view_mode("compare")
    viewer.show_photos([str(ref), str(dup)], 1, str(ref), 93.5)

    assert viewer._ref_panel.path == str(ref)
    assert viewer._dup_panel.path == str(dup)
    assert "200×100" in viewer._ref_panel.info.text()
    assert "100×200" in viewer._dup_panel.info.text()
    html = viewer._dup_panel.info.text()
    assert "93.5 %" in html
    assert "<br>" in html
    assert "#ffc857" in html  # процент выделен цветом

    emitted = []
    viewer.deleteRequested.connect(emitted.append)
    viewer._dup_panel.delete_btn.click()
    assert emitted == [[str(dup)]]
    viewer._ref_panel.delete_btn.click()
    assert emitted[-1] == [str(ref)]


def test_delete_from_compare_stays_in_viewer(tmp_path, monkeypatch):
    a, b, c = (tmp_path / f"{n}.jpg" for n in ("a", "b", "c"))
    for p in (a, b, c):
        Image.new("RGB", (20, 20), (1, 2, 3)).save(p)
    page = _page(tmp_path)
    page._viewer.show_photos([str(a), str(b)], 1, str(a), 90.0)
    page._stack.setCurrentIndex(1)
    page._checked = {str(a)}
    monkeypatch.setattr(page, "_delete_checked", lambda **_k: None)
    monkeypatch.setattr(page, "_current_group_paths", lambda: {str(a), str(b)})
    monkeypatch.setattr(page, "_group_photo_paths", lambda: [str(b), str(c)])

    page._delete_paths_from_viewer([str(a)])
    assert page._stack.currentIndex() == 1
    assert page._viewer._paths == [str(b), str(c)]


def test_three_photos_after_delete_keeps_reference_and_next_duplicate(tmp_path, monkeypatch):
    a, b, c = (tmp_path / f"{n}.jpg" for n in ("a", "b", "c"))
    for p in (a, b, c):
        Image.new("RGB", (20, 20), (4, 5, 6)).save(p)
    page = _page(tmp_path)
    page._viewer.show_photos([str(a), str(b), str(c)], 1, str(a), 88.0)
    page._stack.setCurrentIndex(1)
    page._checked = {str(b)}
    monkeypatch.setattr(page, "_delete_checked", lambda **_k: None)
    monkeypatch.setattr(page, "_current_group_paths", lambda: {str(a), str(b), str(c)})
    # до удаления группа из трёх, файл дубликата уже в Корзине
    monkeypatch.setattr(page, "_group_photo_paths", lambda: [str(a), str(b), str(c)])
    b.unlink()

    page._delete_paths_from_viewer([str(b)])
    assert page._stack.currentIndex() == 1
    assert page._viewer._paths == [str(a), str(c)]
    assert page._viewer._reference == str(a), "эталон должен остаться прежним"
    assert page._viewer._paths[page._viewer._pos] == str(c)


def test_delete_last_duplicate_moves_to_next_pair(tmp_path, monkeypatch):
    a, b, d, e = (tmp_path / f"{n}.jpg" for n in ("a", "b", "d", "e"))
    for p in (a, b, d, e):
        Image.new("RGB", (20, 20), (7, 8, 9)).save(p)
    from app.views.duplicates import _ROLE_PATH
    from PySide6.QtWidgets import QTreeWidgetItem

    page = _page(tmp_path)
    groups = [[str(a), str(b)], [str(d), str(e)]]
    tree = page._groups_exact
    for paths in groups:
        item = QTreeWidgetItem(["group", "2"])
        item.setData(0, _ROLE_PATH, paths)
        tree.addTopLevelItem(item)
    tree.setCurrentItem(tree.topLevelItem(0))
    page._info = {p: {"folder": str(tmp_path), "size": 1, "mtime": 1}
                  for group in groups for p in group}
    page._viewer.show_photos(groups[0], 1, str(a), 90.0)
    page._stack.setCurrentIndex(1)

    monkeypatch.setattr(page, "_delete_checked", lambda **_k: page._prune_tree(tree, {str(b)}))
    monkeypatch.setattr(page, "_current_group_paths", lambda: set(groups[0]))
    monkeypatch.setattr(
        page, "_group_photo_paths",
        lambda: list(tree.currentItem().data(0, _ROLE_PATH) or ()),
    )
    b.unlink()

    page._delete_paths_from_viewer([str(b)])
    assert page._stack.currentIndex() == 1, "просмотр не должен закрываться"
    assert set(page._viewer._paths) == {str(d), str(e)}
    assert tree.currentItem() is tree.topLevelItem(0)


def test_compare_mode_has_pair_arrows_around_carousel():
    viewer = InlineViewer()
    try:
        viewer.show()
        viewer.set_view_mode("compare")
        app.processEvents()
        assert viewer._strip_container.isVisible()
        for btn in (viewer._prev_pair, viewer._next_pair):
            assert btn.objectName() == "navBtn"
            assert btn.width() == 36 and btn.height() == 72
            assert not btn.icon().isNull()
        emitted = []
        viewer.prevPairRequested.connect(lambda: emitted.append(-1))
        viewer.nextPairRequested.connect(lambda: emitted.append(1))
        viewer._prev_pair.click()
        viewer._next_pair.click()
        assert emitted == [-1, 1]
    finally:
        viewer.deleteLater()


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


def test_cancelled_empty_search_restores_cached_groups(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    for p in (a, b):
        Image.new("RGB", (20, 20), (7, 8, 9)).save(p)
    cat = Catalog(tmp_path / "c.db")
    cat.upsert_photos([
        {"path": str(p), "folder": str(tmp_path), "name": p.name, "size": 1, "mtime": 1}
        for p in (a, b)
    ])
    cat.save_duplicate_cache(
        None, 12, True, cat.scope_signature(None), [], [[str(a), str(b)]], [92.0]
    )

    page = DuplicatesPage(cat, str(tmp_path / "thumbs"))
    page._new_ctrl = type(
        "C", (), {
            "exact_groups": [], "similar_groups": [], "_lazy_semantic": False,
            "pair_pct": {}, "phash_by_path": {},
        }
    )()
    page._on_new_finished(cancelled=True)
    assert [set(g) for g in page.similar_groups] == [{str(a), str(b)}]
    assert "кэша" in page._hash_note_lbl.text()


def test_rating_mode_shows_only_rated_folders(tmp_path):
    from app.main_window import MainWindow

    root = tmp_path / "photos"
    a, b = root / "a", root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        for folder, name in ((root, "root.jpg"), (a, "x.jpg"), (b, "y.jpg")):
            p = folder / name
            Image.new("RGB", (10, 10), (1, 2, 3)).save(p)
            win.catalog.upsert_photos([{"path": str(p), "folder": str(folder),
                                       "name": name, "size": 1, "mtime": 1}])
        win.catalog.set_rating(str(a / "x.jpg"), 5)
        win._set_tree_mode("rating")
        app.processEvents()
        root_item = win.tree.find_item_by_path(str(root))[0]
        assert root_item is not None
        root_item.setExpanded(True)
        app.processEvents()
        assert win.tree.find_item_by_path(str(a))[0] is not None
        assert win.tree.find_item_by_path(str(root))[0] is not None  # предок
        assert win.tree.find_item_by_path(str(b))[0] is None
    finally:
        win.close()


def test_rating_mode_icon_and_loader(tmp_path):
    from app.views.folder_tree import rating_icon

    assert not rating_icon().isNull()

    cat = Catalog(tmp_path / "c.db")
    folder = tmp_path / "rated"
    folder.mkdir()
    paths = []
    for i in range(3):
        p = folder / f"{i}.jpg"
        Image.new("RGB", (10, 10), (1, 2, 3)).save(p)
        cat.upsert_photos([{"path": str(p), "folder": str(folder), "name": p.name,
                            "size": 1, "mtime": i}])
        cat.set_rating(str(p), i + 1)
        paths.append(str(p))
    rows = cat.photos_with_ratings()
    assert [r["path"] for r in rows] == list(reversed(paths))
    assert cat.rated_folder_counts() == {str(folder): 3}


def test_unknown_similarity_shows_dash_not_zero(tmp_path):
    from PySide6.QtWidgets import QTreeWidget

    page = _page(tmp_path)
    paths = ["/p/a.jpg", "/p/b.jpg"]
    page._info = {p: {"mtime": 1} for p in paths}
    assert page._group_similarity_pct(paths) is None

    from app.duplicates_presenter import DuplicatesPresenter

    tree = QTreeWidget()
    DuplicatesPresenter(page).fill_groups(tree, [paths], similar=True)
    assert tree.topLevelItem(0).text(2) == "—"


def test_group_cross_folder_badge_and_label(tmp_path):
    """Группа из разных папок: «A ↔ B» в заголовке и метка «2 папки» в дереве."""
    from app.duplicates_presenter import DuplicatesPresenter
    from PySide6.QtWidgets import QTreeWidget

    page = _page(tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    paths = [str(a / "x.jpg"), str(b / "y.jpg")]
    page._info = {p: {"folder": str(f)} for p, f in zip(paths, (a, b), strict=True)}

    label = page._group_folder_label(paths, page._info)
    assert "↔" in label and "a" in label and "b" in label

    tree = QTreeWidget()
    DuplicatesPresenter(page).fill_groups(tree, [paths], similar=False)
    item = tree.topLevelItem(0)
    assert "2 папки" in item.text(0)
    assert not item.icon(0).isNull(), "в дереве должен быть значок межпапочной группы"
    assert str(a) in item.toolTip(0) and str(b) in item.toolTip(0)


def test_inline_thumbs_keep_aspect_ratio(tmp_path):
    """Портретные превью в карусели не должны растягиваться в 80×60."""
    from app.views.duplicates import _InlineThumbTask

    p = tmp_path / "portrait.jpg"
    Image.new("RGB", (60, 100), (40, 90, 140)).save(p)

    class _Signals:
        def __init__(self):
            self.ready = self
            self.image = None

        def emit(self, _row, image, _generation):
            self.image = image

    signals = _Signals()
    _InlineThumbTask(signals, 0, str(p), 1).run()
    assert signals.image is not None
    assert signals.image.width() < signals.image.height()
    assert abs(signals.image.width() / signals.image.height() - 0.6) < 0.05


def test_crop_guides_width_and_sections():
    from app.views.photo_view import PhotoGraphicsView

    view = PhotoGraphicsView()
    rect = QGraphicsRectItem(QRectF(0, 0, 300, 200))
    view.scene().addItem(rect)
    view._crop_rect_item = rect

    view.set_crop_guides(4.0, 9)
    assert rect.pen().widthF() == 4.0
    assert len(view._crop_grid_items) == 4  # сетка 3×3

    view.set_crop_guides(2.0, 16)
    assert rect.pen().widthF() == 2.0
    assert len(view._crop_grid_items) == 6  # сетка 4×4


def test_thumb_slider_has_four_steps(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        assert win.size_slider.minimum() == 0
        assert win.size_slider.maximum() == 3
        assert win.size_slider.singleStep() == 1
        assert win.size_slider.pageStep() == 1
        for value, key in enumerate(("small", "medium", "large", "huge")):
            win.size_slider.setValue(value)
            app.processEvents()
            assert win._thumb_size_key == key
    finally:
        win.close()


def test_startup_page_is_empty_by_default(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win._restored_folder = str(tmp_path / "old")
        win._startup_load()
        app.processEvents()
        assert win.stack.currentWidget() is win.empty
        assert win._current_folder is None
    finally:
        win.close()


def test_root_folders_collapsed_by_default(tmp_path):
    from app.main_window import MainWindow

    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        for folder, name in ((root, "a.jpg"), (sub, "b.jpg")):
            p = folder / name
            Image.new("RGB", (10, 10), (1, 2, 3)).save(p)
            win.catalog.upsert_photos([{"path": str(p), "folder": str(folder),
                                       "name": name, "size": 1, "mtime": 1}])
        win._rebuild_tree()
        app.processEvents()
        item = win.tree.find_item_by_path(str(root))[0]
        assert item is not None
        assert not item.isExpanded()
    finally:
        win.close()


def test_closing_task_queue_keeps_auto_hide():
    from app.ui.task_queue import _TaskQueuePanel

    panel = _TaskQueuePanel()
    panel.show()
    panel._on_close()
    assert panel.isHidden()
    assert panel._auto_hide


def test_i18n_catalogs_switch_language(tmp_path):
    from app import i18n

    i18n.set_language("ru")
    assert i18n.t("settings_title", "Настройки") == "Настройки"
    i18n.set_language("en")
    assert i18n.t("settings_title", "Настройки") == "Settings"
    assert "Build:" in i18n.t("about_text", "")
    i18n.set_language("ru")


def test_about_dialog_shows_current_version(tmp_path):
    from app.main_window import MainWindow
    from app.version import APP_VERSION
    from PySide6.QtWidgets import QMessageBox

    win = MainWindow(tmp_path / "data")
    captured = {}
    original = QMessageBox.about

    def _fake_about(parent, title, text):
        captured["title"] = title
        captured["text"] = text

    QMessageBox.about = staticmethod(_fake_about)
    try:
        win._show_about()
    finally:
        QMessageBox.about = original
        win.close()
    assert APP_VERSION in captured["text"]
    assert "Сборка:" in captured["text"] and "Дата:" in captured["text"]


def test_about_shows_latest_changelog_entries():
    from app import version

    items = version.recent_changes()
    assert items, "CHANGELOG.md должен содержать раздел Unreleased"
    assert "**" not in items[0]
    assert len(items) <= 5
    text = version.about_text()
    assert "Последние изменения:" in text
    assert items[0] in text
    assert "CHANGELOG.md" in text


def test_mode_switch_fits_narrow_panel(tmp_path):
    """Свежий конфиг: узкая панель + длинный заголовок не вытесняют режимы."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win.show()
        win.resize(1366, 768)
        win.splitter.setSizes([260, 900])
        win._panel_title.setText("Стартовая страница")
        app.processEvents()
        panel = win.panel_stack.parentWidget()
        switch = win.tree_mode_switch
        assert switch.geometry().right() <= panel.width() - 8
        # Заголовок панели скрыт: над переключателем нет мёртвой полосы.
        assert not win._panel_title.isVisible()
        assert switch.geometry().top() <= 8
    finally:
        win.close()


def test_switching_back_from_tag_restores_full_folder_tree(tmp_path):
    from app.main_window import MainWindow

    root = tmp_path / "photos"
    a, b = root / "a", root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        for folder, name in ((a, "x.jpg"), (b, "y.jpg")):
            p = folder / name
            Image.new("RGB", (10, 10), (5, 5, 5)).save(p)
            win.catalog.upsert_photos([{"path": str(p), "folder": str(folder),
                                       "name": name, "size": 1, "mtime": 1}])
        win.catalog.apply_tags([str(a / "x.jpg")], add=["Отпуск"])

        win._set_tree_mode("tag")
        app.processEvents()
        assert win.tree.find_item_by_path(str(b))[0] is None

        win._set_tree_mode("tree")
        app.processEvents()
        assert win.tree.find_item_by_path(str(a))[0] is not None
        assert win.tree.find_item_by_path(str(b))[0] is not None
    finally:
        win.close()


def test_ml_errors_are_recorded_and_shown(tmp_path):
    from app.main_window import MainWindow
    from app.ml_indexer import MlIndexer
    from app.views.ml_errors import MlErrorsDialog

    win = MainWindow(tmp_path / "data")
    try:
        broken = tmp_path / "broken.jpg"
        broken.write_bytes(b"not an image")
        indexer = MlIndexer(win.catalog)
        indexer._flush([(str(broken), 1, 0)], "ver", 1)
        assert indexer.failed == 1
        errors = win.catalog.ml_errors()
        assert len(errors) == 1
        assert errors[0]["path"] == str(broken)
        assert "не является" in errors[0]["reason"] or errors[0]["reason"]

        dlg = MlErrorsDialog(win.catalog)
        try:
            assert dlg._table.rowCount() == 1
        finally:
            dlg.deleteLater()

        win.catalog.clear_ml_errors()
        assert win.catalog.ml_error_count() == 0
    finally:
        win.close()


def test_left_and_right_panels_have_separate_collapse_buttons(tmp_path):
    """Панели скрываются кнопками в заголовках и возвращаются полосой у края."""
    from app.catalog import Catalog
    from app.models import PhotoListModel
    from app.views.photo_page import CollapsibleSplitter, PhotoPage
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QWidget

    app = QApplication.instance() or QApplication([])

    # Механика сплиттера: свёрнутая панель занимает collapsed_width, не 0
    split = CollapsibleSplitter(Qt.Orientation.Horizontal)
    split.resize(1000, 400)
    left, middle, right = QWidget(), QWidget(), QWidget()
    for w in (left, middle, right):
        w.setMinimumWidth(100)
        split.addWidget(w)
    split.set_collapsed_width(0, 32)
    split.set_collapsed_width(2, 32)
    split.setSizes([300, 400, 300])
    split.show()
    app.processEvents()
    try:
        split.set_panel_collapsed(0, True)
        app.processEvents()
        sizes = split.sizes()
        assert sizes[0] == 32 and sizes[2] > 0, sizes
        split.set_panel_collapsed(2, True)
        app.processEvents()
        sizes = split.sizes()
        assert sizes[0] == 32 and sizes[2] == 32 and sizes[1] > 0, sizes
        split.set_panel_collapsed(0, False)
        app.processEvents()
        sizes = split.sizes()
        assert sizes[0] > 32 and sizes[2] == 32 and sizes[1] > 0, sizes
        split.set_panel_collapsed(2, False)
        app.processEvents()
        sizes = split.sizes()
        assert sizes[0] > 32 and sizes[2] > 32 and sizes[1] > 0, sizes
    finally:
        split.deleteLater()

    # Реальная страница: кнопки скрытия в заголовках + видимая полоса возврата
    page = PhotoPage(PhotoListModel(Catalog(tmp_path / "c.db")))
    page.resize(1200, 700)
    page.show()
    app.processEvents()
    try:
        assert page.hide_left_btn.isVisible() and page.hide_right_btn.isVisible()
        assert not page.left_rail_btn.isVisible()
        assert not page.right_rail_btn.isVisible()
        # Шапки с кнопками скрытия — вне прокручиваемых панелей (sticky)
        assert page.left_header.isAncestorOf(page.hide_left_btn)
        assert page.right_header.isAncestorOf(page.hide_right_btn)
        assert not page.panel_scroll.isAncestorOf(page.hide_left_btn)
        assert not page.info_scroll.isAncestorOf(page.hide_right_btn)

        # скрыть левую → панель исчезает, у левого края появляется полоса возврата
        page.hide_left_btn.click()
        app.processEvents()
        assert not page.panel_scroll.isVisible()
        assert page.left_rail_btn.isVisible()
        pos = page.left_rail_btn.mapTo(page, QPoint(0, 0))
        assert pos.x() >= 0 and pos.x() + page.left_rail_btn.width() <= page.width()

        # выбор панелей сохраняется в настройках
        from app.config import settings

        assert str(settings().value("viewer/left_panel_collapsed")).lower() == "true"

        # вернуть левую
        page.left_rail_btn.click()
        app.processEvents()
        assert page.panel_scroll.isVisible()
        assert not page.left_rail_btn.isVisible()

        # скрыть правую → полоса возврата остаётся внутри окна (не за краем)
        page.hide_right_btn.click()
        app.processEvents()
        assert not page.info_scroll.isVisible()
        assert page.right_rail_btn.isVisible()
        pos = page.right_rail_btn.mapTo(page, QPoint(0, 0))
        assert pos.x() >= 0 and pos.x() + page.right_rail_btn.width() <= page.width(), pos

        # новая страница восстанавливает сохранённое состояние панелей
        page2 = PhotoPage(PhotoListModel(Catalog(tmp_path / "c2.db")))
        page2.resize(1200, 700)
        page2.show()
        app.processEvents()
        app.processEvents()
        try:
            assert page2._body.is_collapsed(2)
            assert not page2.info_scroll.isVisible()
            assert page2.right_rail_btn.isVisible()
        finally:
            page2.close()

        # вернуть правую
        page.right_rail_btn.click()
        app.processEvents()
        assert page.info_scroll.isVisible()
        assert not page.right_rail_btn.isVisible()
    finally:
        page.close()


def test_cross_folder_role_in_photo_model(tmp_path):
    from app.models import PhotoListModel

    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.setPhotos([
        {"path": "/a/x.jpg", "name": "x.jpg", "folder": "/a", "size": 1,
         "mtime": 1, "cross_folder": True},
        {"path": "/b/y.jpg", "name": "y.jpg", "folder": "/b", "size": 1,
         "mtime": 1},
    ])
    assert model.data(model.index(0), model.CrossFolderRole) is True
    assert model.data(model.index(1), model.CrossFolderRole) is False


def test_rating_and_tags_roles_in_photo_model(tmp_path):
    from app.models import PhotoListModel

    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.setPhotos([
        {"path": "/a/x.jpg", "name": "x.jpg", "folder": "/a", "size": 1,
         "mtime": 1, "rating": 7, "tags": "отпуск|море"},
        {"path": "/b/y.jpg", "name": "y.jpg", "folder": "/b", "size": 1,
         "mtime": 1},
    ])
    assert model.data(model.index(0), model.RatingRole) == 7
    assert model.data(model.index(0), model.TagsRole) == ["отпуск", "море"]
    assert model.data(model.index(1), model.RatingRole) == 0
    assert model.data(model.index(1), model.TagsRole) == []


def test_compare_caption_elides_long_name_to_one_line(tmp_path):
    """Длинное имя в режиме сравнения усекается, % остаётся видимым."""
    viewer = InlineViewer()
    viewer._similarity = 99.4
    viewer._paths = [str(tmp_path / "x.jpg"), str(tmp_path / "other" / "y.jpg")]
    label = QLabel()
    label.resize(300, 40)
    name = "long_sample_photo_name_2020.10.27_collection_part_01_item_0042.jpg"
    text = viewer._photo_info(str(tmp_path / name), label)
    assert "…" in text
    assert text.count("<br>") == 2
    assert "99.4 %" in text
    assert "↔" in text and "#ffc857" in text
    assert str(tmp_path) in label.toolTip(), "полный путь должен быть в тултипе"
    assert "…" in text and tmp_path.name[-10:] in text
    viewer.deleteLater()
    label.deleteLater()


def test_crop_grid_survives_image_reload(tmp_path):
    """После scene.clear() сетка кадрирования не должна падать на removeItem."""
    from app.views.photo_view import PhotoGraphicsView

    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    Image.new("RGB", (40, 30), (10, 20, 30)).save(a)
    Image.new("RGB", (40, 30), (30, 20, 10)).save(b)

    view = PhotoGraphicsView()
    assert view.load(str(a))
    view.enterCropMode()
    rect_item = QGraphicsRectItem(0, 0, 10, 10)
    view._scene.addItem(rect_item)
    view._crop_rect_item = rect_item
    view._update_crop_grid()
    assert view._crop_grid_items
    # загрузка другого файла очищает сцену и удаляет линии сетки
    assert view.load(str(b))
    view.cancelCrop()  # раньше здесь был RuntimeError
    assert not view.inCropMode()
    view.deleteLater()


def test_start_page_enforced_against_late_signal(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win._startup_load()
        win.stack.setCurrentWidget(win.grid)  # имитация позднего фонового сигнала
        win._enforce_start_page()
        assert win.stack.currentWidget() is win.empty
    finally:
        win.close()


def test_startup_page_survives_autoscan(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win._startup_load()
        win._on_folder_scanned("/root", {"/root": 1})
        app.processEvents()
        assert win.stack.currentWidget() is win.empty
    finally:
        win.close()


def test_tag_mode_shows_tagged_folders_tree(tmp_path):
    from app.main_window import MainWindow

    root = tmp_path / "photos"
    a, b = root / "a", root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    win = MainWindow(tmp_path / "data")
    try:
        win.catalog.add_root(str(root))
        for folder, name in ((root, "r.jpg"), (a, "x.jpg"), (b, "y.jpg")):
            p = folder / name
            Image.new("RGB", (10, 10), (1, 2, 3)).save(p)
            win.catalog.upsert_photos([{"path": str(p), "folder": str(folder),
                                       "name": name, "size": 1, "mtime": 1}])
        win.catalog.apply_tags([str(a / "x.jpg")], add=["Отпуск"])
        win._set_tree_mode("tag")
        app.processEvents()
        assert win.tree.mode == "tag"
        assert win.panel_stack.currentWidget() is win.tree
        root_item = win.tree.find_item_by_path(str(root))[0]
        assert root_item is not None
        root_item.setExpanded(True)
        app.processEvents()
        assert win.tree.find_item_by_path(str(a))[0] is not None
        assert win.tree.find_item_by_path(str(b))[0] is None
    finally:
        win.close()


def test_duplicates_queue_not_shown_when_empty(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win._task_queue.hide()
        win._show_duplicates_queue()
        assert win._task_queue.isHidden()
    finally:
        win.close()


def test_empty_task_queue_is_hidden():
    from app.ui.task_queue import _TaskQueuePanel

    panel = _TaskQueuePanel()
    panel.show()
    panel.add_task("scan", "Тест")
    row = panel._tasks["scan"]
    panel.set_status("scan", "completed")
    panel._remove_if_same("scan", row)
    assert panel._tasks == {}
    assert panel.isHidden()


def test_groups_without_real_score_are_hidden(tmp_path):
    page = _page(tmp_path)
    a, b = "/p/a.jpg", "/p/b.jpg"
    page._info = {p: {"mtime": 1, "folder": "/p"} for p in (a, b)}
    page._all_similar = [[a, b]]
    page._new_ctrl = None
    page._cache_scores = {}
    page._recluster()
    assert page.similar_groups == []


def test_crop_area_can_be_locked_and_moved():
    from app.views.photo_view import PhotoGraphicsView

    view = PhotoGraphicsView()
    item = QGraphicsPixmapItem()
    item.setPixmap(QPixmap(300, 200))
    view.scene().addItem(item)
    view._item = item
    rect = QGraphicsRectItem(QRectF(0, 0, 300, 200))
    view.scene().addItem(rect)
    view._crop_rect_item = rect
    view._crop_local_rect = QRectF(50, 50, 100, 80)
    view._crop_move_start = QPointF(60, 60)
    view._crop_move_rect = QRectF(view._crop_local_rect)

    view._move_crop_to(QPointF(90, 70))
    assert view._crop_local_rect.topLeft() == QPointF(80, 60)

    view.set_crop_locked(True)
    assert view.crop_locked()
    view.set_crop_locked(False)
    assert not view.crop_locked()


def test_tags_dialog_rows_separate_colored_chip(tmp_path):
    from app.views.tags import TagsDialog

    cat = Catalog(tmp_path / "c.db")
    cat.add_tag("test")
    dlg = TagsDialog(cat, [])
    box = dlg._checks[0]
    assert box.icon().isNull()
    chips = [lbl for lbl in dlg.findChildren(QLabel) if not lbl.pixmap().isNull()]
    assert chips


def test_photo_page_has_separate_edit_and_info_panels(tmp_path):
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage

    model = PhotoListModel(str(tmp_path / "thumbs"))
    page = PhotoPage(model)
    assert page.findChild(QWidget, "editPanel") is not None
    info = page.findChild(QWidget, "infoPanel")
    assert info is not None
    assert page.tags_btn.parent() is info
    assert page.rating_label.parent() is info
    assert page.location_label.parent() is info
    assert page.crop_btn.parent() is not info


def test_context_menu_has_rating_1_to_10():
    from app.ui.context_menus import ContextMenuFactory
    from PySide6.QtWidgets import QMenu

    menu = QMenu()
    calls = []
    sub = ContextMenuFactory.add_rating(menu, calls.append)
    titles = [a.text() for a in sub.actions()]
    assert titles[0] == "Без оценки"
    assert titles[1:] == [f"{n} ★" for n in range(1, 11)]
    sub.actions()[7].trigger()  # 7 звёзд
    assert calls == [7]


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


def test_language_switch_retranslates_menu(tmp_path):
    from app.i18n import get_language, set_language
    from app.main_window import MainWindow

    previous = get_language()
    win = MainWindow(tmp_path / "data")
    try:
        set_language("en")
        win._retranslate_ui()
        en_titles = [a.text() for a in win.menuBar().actions()]
        assert "File" in en_titles and "View" in en_titles
        assert "Файл" not in en_titles
        assert "Search by file name or folder" in win.search.placeholderText()

        set_language("ru")
        win._retranslate_ui()
        ru_titles = [a.text() for a in win.menuBar().actions()]
        assert "Файл" in ru_titles and "Вид" in ru_titles
        assert "File" not in ru_titles
        assert "Поиск по имени файла" in win.search.placeholderText()
    finally:
        set_language(previous)
        win.close()


def test_english_mode_translates_status_dialogs(tmp_path):
    from app.coordinators_maintenance import CleanupReportDialog
    from app.i18n import get_language, set_language
    from app.views.ml_errors import MlErrorsDialog

    previous = get_language()
    set_language("en")
    cleanup = CleanupReportDialog([], [])
    errors = MlErrorsDialog(Catalog(tmp_path / "c.db"))
    try:
        assert cleanup.windowTitle() == "Delete empty folders"
        assert "No empty folders found" in cleanup.findChild(QLabel).text()
        assert errors.windowTitle() == "ML indexing errors"
        assert "Files with errors: 0" in errors._head.text()
        assert errors._table.horizontalHeaderItem(0).text() == "File"
    finally:
        cleanup.close()
        errors.close()
        set_language(previous)


def test_stats_text_is_translated():
    from app.feed import stats_text
    from app.i18n import get_language, set_language

    previous = get_language()
    photos = [{"folder": "/demo", "size": 2 * 1024 ** 2, "width": 10, "height": 10}]
    try:
        set_language("en")
        en = stats_text(photos, 0.0012)
        assert "Showing 1 photos in 1 folder" in en
        assert "MB" in en and "Показано" not in en
        set_language("ru")
        ru = stats_text(photos, 0.0012)
        assert "Показано 1 фото в 1 папке" in ru
    finally:
        set_language(previous)


def test_click_folder_on_start_page_opens_subtree(qapp, tmp_path, monkeypatch):
    """Клик по корню на стартовой должен грузить фото из подпапок."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    called: list[str] = []
    monkeypatch.setattr(
        win._lib_ctrl, "on_folder_selected",
        lambda path, *args, **kwargs: called.append(path),
    )
    try:
        win._start_page_active = True
        win._user_navigated = False
        win.tree._user_action_pending = True  # mousePressEvent дерева
        win._on_folder_selected(str(tmp_path))
        assert called == [str(tmp_path)]
        assert win._current_folder == str(tmp_path)
        assert not win._start_page_active
    finally:
        win.close()


def test_programmatic_tree_selection_does_not_emit(qapp, tmp_path):
    from app.views.folder_tree import FolderTree

    root = str(tmp_path / "root")
    child = str(tmp_path / "root" / "child")
    tree = FolderTree()
    tree.rebuild([
        {"path": root, "parent": str(tmp_path), "name": "root", "photo_count": 0},
        {"path": child, "parent": root, "name": "child", "photo_count": 2},
    ])
    emitted: list[str] = []
    tree.folderSelected.connect(emitted.append)
    assert tree.select_path(child) is True
    # Сигнал сохраняем (на него рассчитывают скрипты и восстановление),
    # но он НЕ помечен как пользовательский — стартовая остаётся чистой.
    assert emitted == [child]
    assert tree._user_action_pending is False
    assert tree.currentItem().data(0, int(Qt.ItemDataRole.UserRole)) == child


def test_file_ops_mixin_group_helpers(tmp_path):
    """Характеризация вынесенных файловых операций: фильтр/перепись/перегруппировка."""
    from app.views.duplicates_file_ops import DuplicatesFileOpsMixin

    page = _page(tmp_path)
    assert isinstance(page, DuplicatesFileOpsMixin)

    # Фильтр выбывших файлов: группы <2 растворяются
    assert page._filter_groups(
        [["/a", "/b", "/c"], ["/x", "/y"]], {"/b"}
    ) == [["/a", "/c"], ["/x", "/y"]]

    # Перепись путей после перемещения (включая进行评估 оценки и отметки)
    page.exact_groups = [["/a", "/b"]]
    page.similar_groups = [["/a", "/c"]]
    page._all_similar = [["/a", "/b"], ["/a", "/c"]]
    page._cache_scores = {("/a", "/b"): 90}
    page._checked = {"/b"}
    page._ensure_info = lambda _groups: None
    page._rewrite_group_paths({"/b": "/new/b"})
    assert page.exact_groups == [["/a", "/new/b"]]
    assert page.similar_groups == [["/a", "/c"]]
    assert page._checked == {"/new/b"}
    assert page._cache_scores == {("/a", "/new/b"): 90}

    # Перегруппировка: файл уходит из одной группы и попадает в целевую
    page._all_similar = [["/a", "/b"], ["/c", "/d"]]
    page._info = {p: {} for p in ("/a", "/b", "/c", "/d")}
    page._cache_scores = {("/a", "/b"): 80, ("/c", "/d"): 70}
    page._recluster = lambda: None
    page._save_cache = lambda: None
    page._searched_once = False
    page._on_regroup(["/b"], ["/c", "/d"])
    assert page._all_similar == [["/c", "/d", "/b"]]
    assert ("/a", "/b") not in page._cache_scores
    assert ("/c", "/d") in page._cache_scores
