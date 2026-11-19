"""Drag-and-Drop: перенос файла из сетки фото в папку дерева.

Регрессия ПРОБЛЕМЫ «не работает Drag-and-Drop между папками»:
  1. перетаскивание невыделенного фото не начиналось вовсе;
  2. drop на пустое место дерева отбрасывался запрещающим курсором;
  3. mime сетки должен содержать file:// URL файлов.
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from app.models import PhotoListModel
from app.views.folder_tree import FolderTree
from app.views.photo_grid import PhotoGridView
from PySide6.QtCore import QEvent, QItemSelectionModel, QMimeData, QPoint, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

app = QApplication.instance() or QApplication([])


@pytest.fixture
def grid_and_file(tmp_path):
    src = tmp_path / "123"
    src.mkdir()
    img = src / "photo1.jpg"
    img.write_bytes(b"x" * 10)

    model = PhotoListModel(thumbs_dir=str(tmp_path))
    model.setPhotos([
        {"path": str(img), "name": "photo1.jpg", "folder": str(src),
         "size": 10, "mtime": 1},
    ])
    grid = PhotoGridView()
    grid.setModel(model)
    grid.resize(800, 600)
    grid.show()
    QTest.qWaitForWindowExposed(grid)
    return grid, model, img


def _press_and_drag(grid, model):
    """Нажать на карточку первого фото и сдвинуть мышь дальше порога drag."""
    idx = model.index(model.photoRows()[0], 0)
    grid.setCurrentIndex(idx)
    rect = grid.visualRect(idx)
    QTest.mousePress(
        grid.viewport(), Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier, rect.center(),
    )
    QTest.mouseMove(
        grid.viewport(), rect.center() + QPoint(30, 10),
    )


def test_drag_unselected_photo_starts_drag(grid_and_file, monkeypatch):
    """Тянем невыделенное фото: drag обязан начаться (неявное выделение)."""
    grid, model, img = grid_and_file
    captured = {}

    class FakeDrag:
        def __init__(self, parent):
            pass

        def setMimeData(self, md):
            captured["mime"] = md

        def setPixmap(self, pm):
            pass

        def exec(self, actions):
            captured["started"] = True
            return 0

    import app.views.photo_grid as pg
    monkeypatch.setattr(pg, "QDrag", FakeDrag)

    _press_and_drag(grid, model)
    QTest.qWait(1)

    assert captured.get("started"), "перетаскивание невыделенного фото не началось"
    mime = captured["mime"]
    assert mime.hasUrls(), "mime без URL — дерево не примет такой drag"
    urls = [u.toLocalFile() for u in mime.urls()]
    assert os.path.normpath(str(img)) in [os.path.normpath(u) for u in urls]
    # неявное выделение: ровно перетаскиваемый файл
    sel = grid.selectionModel().selectedIndexes()
    assert len(sel) == 1 and sel[0].row() == model.photoRows()[0]


def test_drag_selected_photo_starts_drag(grid_and_file, monkeypatch):
    """Тянем уже выделенное фото — базовый сценарий."""
    grid, model, img = grid_and_file
    captured = {}

    class FakeDrag:
        def __init__(self, parent):
            pass

        def setMimeData(self, md):
            captured["mime"] = md

        def setPixmap(self, pm):
            pass

        def exec(self, actions):
            captured["started"] = True
            return 0

    import app.views.photo_grid as pg
    monkeypatch.setattr(pg, "QDrag", FakeDrag)

    idx = model.index(model.photoRows()[0], 0)
    grid.selectionModel().select(
        idx,
        QItemSelectionModel.SelectionFlag.Select
        | QItemSelectionModel.SelectionFlag.Rows,
    )
    _press_and_drag(grid, model)
    QTest.qWait(1)

    assert captured.get("started")
    assert captured["mime"].hasUrls()


def _tree_with_target(tmp_path, target_dir):
    tree = FolderTree()
    tree.resize(300, 400)
    item = QTreeWidgetItem([os.path.basename(str(target_dir))])
    item.setData(0, int(Qt.ItemDataRole.UserRole), str(target_dir))
    tree.addTopLevelItem(item)
    tree.setCurrentItem(item)
    tree.show()
    QTest.qWaitForWindowExposed(tree)
    return tree


def _drag_events(mime, pos):
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    enter = QDragEnterEvent(
        pos, actions, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    move = QDragMoveEvent(
        pos, actions, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        QEvent.Type.DragMove,
    )
    drop = QDropEvent(
        pos, actions, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    return enter, move, drop


def test_tree_accepts_drop_on_item(tmp_path):
    """Drop на строку папки: файлы принимаются, сигнал с целевой папкой."""
    src = tmp_path / "123"
    target = tmp_path / "wallpaper"
    src.mkdir()
    target.mkdir()
    img = src / "photo1.jpg"
    img.write_bytes(b"x" * 10)

    tree = _tree_with_target(tmp_path, target)
    rect = tree.visualItemRect(tree.topLevelItem(0))
    pos = rect.center()

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(img))])
    enter, move, drop = _drag_events(mime, pos)
    tree.dragEnterEvent(enter)
    assert enter.isAccepted(), "dragEnter не принят — запрещающий курсор"
    tree.dragMoveEvent(move)
    assert move.isAccepted(), "dragMove не принят — запрещающий курсор"

    got = []
    tree.filesDropped.connect(lambda files, t: got.append((files, t)))
    tree.dropEvent(drop)
    assert drop.isAccepted()
    assert got and got[0][1] == str(target)
    assert os.path.normpath(str(img)) in [os.path.normpath(f) for f in got[0][0]]


def test_tree_accepts_drop_on_empty_area(tmp_path):
    """Drop на пустое место ниже строк: цель — выделенная папка, а не отказ."""
    src = tmp_path / "123"
    target = tmp_path / "wallpaper"
    src.mkdir()
    target.mkdir()
    img = src / "photo1.jpg"
    img.write_bytes(b"x" * 10)

    tree = _tree_with_target(tmp_path, target)
    pos = QPoint(150, 350)  # заведомо ниже единственной строки

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(img))])
    enter, move, drop = _drag_events(mime, pos)
    tree.dragEnterEvent(enter)
    assert enter.isAccepted()
    tree.dragMoveEvent(move)
    assert move.isAccepted(), "drop на пустое место дерева отбрасывается"

    got = []
    tree.filesDropped.connect(lambda files, t: got.append((files, t)))
    tree.dropEvent(drop)
    assert drop.isAccepted()
    assert got and got[0][1] == str(target)
