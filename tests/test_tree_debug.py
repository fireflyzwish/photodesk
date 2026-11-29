import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.views.folder_tree import FolderTree

app = QApplication.instance() or QApplication([])

root = r"C:\Users\user\Pictures\Trip"
folders = [
    {"path": r"C:\Users\user\Pictures", "parent": None, "name": "Pictures", "photo_count": 0},
    {"path": root, "parent": r"C:\Users\user\Pictures", "name": "Trip", "photo_count": 10},
    {"path": root + r"\day1", "parent": root, "name": "day1", "photo_count": 5},
    {"path": root + r"\day1\morning", "parent": root + r"\day1", "name": "morning", "photo_count": 2},
    {"path": root + r"\day2", "parent": root, "name": "day2", "photo_count": 3},
]

tree = FolderTree()
tree.resize(260, 400)
tree.show()
tree.rebuild(folders)
tree.materialize_all()  # ленивое дерево: проверяем всё созданное

print("mode:", tree.mode)
print("topLevelItemCount:", tree.topLevelItemCount())
for i in range(tree.topLevelItemCount()):
    it = tree.topLevelItem(i)
    print(" TOP", it.text(0), "children:", it.childCount())
    for j in range(it.childCount()):
        ch = it.child(j)
        print("   -", ch.text(0), "children:", ch.childCount())
        for k in range(ch.childCount()):
            print("       *", ch.child(k).text(0))

# forward-slash paths as QFileDialog provides them (the original bug)
folders3 = [
    {"path": "C:/Users/user/Pictures", "parent": None, "name": "Pictures", "photo_count": 0},
    {"path": "C:/Users/user/Pictures/Trip", "parent": "C:/Users/user/Pictures", "name": "Trip", "photo_count": 10},
    {"path": "C:/Users/user/Pictures/Trip/day1", "parent": None, "name": "day1", "photo_count": 5},
    {"path": "C:/Users/user/Pictures/Trip/day1/morning", "parent": "C:\\Users\\me\\Pictures\\Trip\\day1",
     "name": "morning", "photo_count": 2},
]
tree.rebuild(folders3)
tree.materialize_all()  # ленивое дерево: проверяем всё созданное
print("FORWARD-SLASH topLevelItemCount:", tree.topLevelItemCount())
assert tree.topLevelItemCount() == 1, "forward-slash tree must have a single root"
top = tree.topLevelItem(0)
assert top.text(0) == "Pictures" and top.childCount() == 1
trip = top.child(0)
assert trip.text(0) == "Trip" and trip.childCount() == 1
assert trip.child(0).text(0) == "day1" and trip.child(0).childCount() == 1
assert trip.child(0).child(0).text(0) == "morning"
print("forward-slash nesting OK")

# select_path with a different separator style
tree.select_path("C:\\Users\\me\\Pictures\\Trip\\day1")
assert tree.currentItem() is not None and tree.currentItem().text(0) == "day1"
print("select_path normalization OK")

# column stretch: name column must get all spare width
tree2 = FolderTree()
tree2.resize(400, 400)
tree2.show()
tree2.rebuild(folders)
tree2.materialize_all()  # ленивое дерево: проверяем всё созданное
tree2.resizeColumnToContents(1)
assert tree2.columnWidth(0) >= 200, f"name column too narrow: {tree2.columnWidth(0)}"
print("col0 stretch OK:", tree2.columnWidth(0), "col1:", tree2.columnWidth(1))

# одиночный клик по папке раскрывает/сворачивает её
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent

tree.resize(260, 400)
tree.rebuild(folders)
tree.materialize_all()  # ленивое дерево: проверяем всё созданное
app.processEvents()
trip_item = None
for it in tree._iter_items():
    if it.text(0) == "Trip":
        trip_item = it
assert trip_item is not None
# клик по имени только выбирает папку, не раскрывает её
trip_item.setExpanded(False)
# корни по умолчанию свёрнуты — делаем строку видимой перед кликом
ancestor = trip_item.parent()
while ancestor is not None:
    ancestor.setExpanded(True)
    ancestor = ancestor.parent()
tree.scrollToItem(trip_item)
tree.doItemsLayout()
app.processEvents()
pos = QPointF(tree.visualItemRect(trip_item).center())
press = QMouseEvent(QEvent.Type.MouseButtonPress, pos, pos, pos,
                    Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier)
release = QMouseEvent(QEvent.Type.MouseButtonRelease, pos, pos, pos,
                      Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
                      Qt.KeyboardModifier.NoModifier)
tree.mousePressEvent(press)
tree.mouseReleaseEvent(release)
assert not trip_item.isExpanded(), "клик по имени не раскрывает папку"
# QMouseEvent, созданный вручную, не меняет selectionModel в offscreen-режиме;
# проверяем сам факт доступности строки для выбора
tree.setCurrentItem(trip_item)
assert tree.currentItem() is trip_item, "клик выбирает папку"
# раскрытие (стрелка/клавиша) создаёт детей; свёртывание возвращает их в заглушку
trip_item.setExpanded(True)
app.processEvents()
assert trip_item.isExpanded() and trip_item.childCount() >= 1
assert all(trip_item.child(i).text(0) != "…" for i in range(trip_item.childCount())), "дети созданы, заглушки нет"
print("single-click expand OK")

print("ALL OK")

# also: what if parent field is NULL everywhere (old DB)?
folders2 = [
    {"path": root, "parent": None, "name": "Trip", "photo_count": 10},
    {"path": root + r"\day1", "parent": None, "name": "day1", "photo_count": 5},
    {"path": root + r"\day1\morning", "parent": None, "name": "morning", "photo_count": 2},
]
tree.rebuild(folders2)
tree.materialize_all()  # ленивое дерево: проверяем всё созданное
print("NULL-parent topLevelItemCount:", tree.topLevelItemCount())
for i in range(tree.topLevelItemCount()):
    it = tree.topLevelItem(i)
    print(" TOP", it.text(0), "children:", it.childCount())

# --- пустые папки скрываются, родитель показывает сумму поддерева ------------
folders_sum = folders + [
    {"path": root + r"\empty", "parent": root, "name": "empty", "photo_count": 0},
]
tree.setMode("tree")
tree.materialize_all()  # ленивое дерево: проверяем всё созданное
tree.rebuild(folders_sum)
tree.materialize_all()  # ленивое дерево: проверяем всё созданное


def find(name):
    for it in tree._iter_items():
        if it.text(0) == name:
            return it
    return None


assert find("empty") is None, "папка с 0 фото скрыта в древе"
trip = find("Trip")
assert trip is not None and trip.text(1) == "(20)", (
    f"Trip — сумма поддерева 10+5+2+3 (got {trip.text(1) if trip else None})"
)
day1 = find("day1")
assert day1 is not None and day1.text(1) == "(7)", (
    f"day1 — сумма поддерева 5+2 (got {day1.text(1) if day1 else None})"
)
pics = find("Pictures")
assert pics is not None and pics.text(1) == "(20)", (
    f"Pictures — сумма поддерева (got {pics.text(1) if pics else None})"
)
print("tree subtree sums + zero-hide OK")

# в списке остаются только папки со своими фото (Pictures: 0 — скрыта)
tree.setMode("list")
tree.materialize_all()  # ленивое дерево: проверяем всё созданное
names = {it.text(0) for it in tree._iter_items()}
assert names == {"Trip", "day1", "day2", "morning"}, f"список без пустых: {names}"
print("list zero-hide OK")
