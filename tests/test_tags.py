"""Теги: CRUD в каталоге, каскады, перенос фото, диалог назначения,
панель тегов, лента тега и фильтр в главном окне."""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main_window as mw  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from app.views.tags import TagPanel, TagsDialog, tag_color  # noqa: E402
from PIL import Image  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def pump(seconds: float):
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def make(path, color=(10, 20, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_tags_"))

# ============================================================ Catalog: CRUD
cat = Catalog(tmp / "cat.db")
p1 = os.path.normpath(str(tmp / "root" / "a.jpg"))
p2 = os.path.normpath(str(tmp / "root" / "b.jpg"))
p3 = os.path.normpath(str(tmp / "other" / "c.jpg"))
conn = cat._conn()
for p in (p1, p2, p3):
    folder = os.path.dirname(p)
    conn.execute(
        "INSERT INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        (p, folder, os.path.basename(p), 1, 1),
    )
    conn.execute(
        "INSERT OR IGNORE INTO folders(path,name,photo_count) VALUES(?,?,0)",
        (folder, os.path.basename(folder)),
    )
conn.commit()
conn.close()

check(cat.list_tags() == [], "новая база: тегов нет")

cat.add_tag("Отпуск")
cat.add_tag("семья")
check(
    [n for n, _ in cat.list_tags()] == ["Отпуск", "семья"],
    "add_tag: два тега по алфавиту (регистр не важен)",
)
check(cat.add_tag("  ") == "", "add_tag: пустое имя игнорируется")

cat.apply_tags([p1, p2], add=["Отпуск"])
cat.apply_tags([p1], add=["семья", "город"])
check(
    dict(cat.list_tags()) == {"Отпуск": 2, "семья": 1, "город": 1},
    f"list_tags: счётчики (got {dict(cat.list_tags())})",
)
check(
    cat.tags_for_photo(p1) == ["город", "Отпуск", "семья"],
    f"tags_for_photo: все теги по алфавиту (got {cat.tags_for_photo(p1)})",
)
check(cat.tags_for_photo(p3) == [], "tags_for_photo: у непомеченного — пусто")

# повторное применение того же тега не создаёт дублей
cat.apply_tags([p1], add=["Отпуск"])
check(dict(cat.list_tags())["Отпуск"] == 2, "apply_tags: повтор — без дублей")

# rename c merge: «город» → «Отпуск»
cat.rename_tag("город", "Отпуск")
check(
    dict(cat.list_tags()) == {"Отпуск": 2, "семья": 1},
    f"rename_tag: слияние тегов (got {dict(cat.list_tags())})",
)
check(
    cat.tags_for_photo(p1) == ["Отпуск", "семья"],
    f"rename-merge: p1 помечен обоими (got {cat.tags_for_photo(p1)})",
)

# переименование без конфликта
cat.rename_tag("семья", "Семья 2026")
check(
    [n for n, _ in cat.list_tags()] == ["Отпуск", "Семья 2026"],
    "rename_tag: обычное переименование",
)

# photos_with_tag / tag_counts_for
check(
    [r["path"] for r in cat.photos_with_tag("Отпуск")] == [p1, p2],
    "photos_with_tag: оба фото",
)
check(
    [r["path"] for r in cat.photos_with_any_tag()] == [p1, p2],
    "photos_with_any_tag: только фото с тегами (p3 без тегов — нет)",
)
check(
    cat.tag_counts_for([p1, p2]) == {"Отпуск": 2, "Семья 2026": 1},
    f"tag_counts_for (got {cat.tag_counts_for([p1, p2])})",
)

# поиск по имени тега
check(
    [r["path"] for r in cat.search_photos("Отпуск")] == [p1, p2],
    "search_photos: тег входит в поиск",
)
check(
    all(r["path"] != p3 for r in cat.search_photos("семья")),
    "search_photos: непомеченные не попадают",
)

# delete_tag чистит назначения
cat.delete_tag("Семья 2026")
check(
    [n for n, _ in cat.list_tags()] == ["Отпуск"],
    "delete_tag: тег исчез из списка",
)
check(
    cat.tags_for_photo(p1) == ["Отпуск"],
    "delete_tag: назначения удалены каскадом",
)

# ============================================================ каскады
# удаление фото из базы чистит photo_tags (ON DELETE CASCADE)
conn = cat._conn()
conn.execute("DELETE FROM photos WHERE path=?", (p3,))
conn.commit()
conn.close()
check(cat.list_tags() == [("Отпуск", 2)], "каскад: удаление фото не тронуло другие теги")

conn = cat._conn()
n_pt = conn.execute("SELECT COUNT(*) AS n FROM photo_tags").fetchone()["n"]
conn.close()
check(n_pt == 2, f"каскад: две записи photo_tags (got {n_pt})")

# перенос фото сохраняет теги (ON UPDATE CASCADE)
dst = os.path.normpath(str(tmp / "moved" / "a2.jpg"))
cat.move_photos([(p1, dst)])
check(
    cat.tags_for_photo(dst) == ["Отпуск"],
    f"move_photos: тег переехал вместе с фото (got {cat.tags_for_photo(dst)})",
)
check(
    {r["path"] for r in cat.photos_with_tag("Отпуск")} == {p2, dst},
    "photos_with_tag: новый путь на месте",
)

# ============================================================ окно + панель
win = MainWindow(tmp / "data")
win.show()
pump(0.3)

check(
    all(win.tree_mode_switch.widget(k) is not None for k in ("list", "tree", "tag")),
    "переключатель: три кнопки (список/древо/теги)",
)

# режим «теги»: дерево папок с помеченными фото (как для оценок)
win._set_tree_mode("tag")
pump(0.1)
check(
    win.panel_stack.currentWidget() is win.tree,
    "режим tag: показано дерево папок с тегами",
)
check(
    win._panel_title.text() == "Папки с тегами",
    f"заголовок панели: «Папки с тегами» (got {win._panel_title.text()!r})",
)
win._set_tree_mode("tree")
pump(0.1)
check(
    win.panel_stack.currentWidget() is win.tree,
    "режим tree: дерево снова показано",
)
check(
    win._panel_title.text() == "Папки",
    f"заголовок панели: «Папки» (got {win._panel_title.text()!r})",
)

# панель тегов заполнена из базы окна (пока пуста)
win._refresh_tags()
check(
    win.tag_panel.currentTag() == "",
    "пустая панель: выбрано «Все теги»",
)

# наполнить базу окна: папка с фото + теги
root = tmp / "lib"
make(root / "x.jpg")
make(root / "y.jpg")
make(root / "z.jpg")  # без тегов — не должен попадать в «Все теги»
win._scan_root(str(root), select=True)
pump(1.5)
xp = os.path.normpath(str(root / "x.jpg"))
yp = os.path.normpath(str(root / "y.jpg"))
zp = os.path.normpath(str(root / "z.jpg"))
win.catalog.apply_tags([xp], add=["Избранное"])
win.catalog.apply_tags([xp, yp], add=["Путешествие"])
win._refresh_tags()
pump(0.1)

items = {
    win.tag_panel.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole):
    win.tag_panel.tree.topLevelItem(i).text(1)
    for i in range(win.tag_panel.tree.topLevelItemCount())
}
check(
    items == {"": "", "Избранное": "1", "Путешествие": "2"},
    f"панель: теги со счётчиками (got {items})",
)

# клик по тегу → лента тега (секции по папкам)
win.tag_panel.selectTag("Путешествие")  # setCurrentItem эмитит tagSelected
pump(0.2)
check(win._current_tag == "Путешествие", "выбор тега: состояние активно")
check(
    sorted(win.model.paths()) == [xp, yp],
    f"лента тега: оба фото (got {win.model.paths()})",
)
check(
    win.stack.currentWidget() is win.grid,
    "лента тега: показана сетка",
)

# выбор папки снимает тег
win._load_folder(str(root), scan=False)
pump(0.2)
check(win._current_tag == "", "папка: выбор тега снят")
check(
    win.tag_panel.currentTag() == "",
    "папка: в панели выбрано «Все теги»",
)

# «Все теги»: только фото с тегами (z.jpg без тега не показывается)
win.tag_panel.selectTag("Избранное")
pump(0.2)
check(win._current_tag == "Избранное", "тег снова выбран")
win.tag_panel.selectTag("")
pump(3.0)
check(win._current_tag == "", "«Все теги»: выбор тега снят")
check(
    sorted(win.model.paths()) == [xp, yp],
    f"«Все теги»: только фото с тегами (got {win.model.paths()})",
)
check(
    zp not in win.model.paths(),
    "«Все теги»: фото без тега не показано",
)
check(
    "все теги" in win._panel_title.text().lower(),
    f"заголовок ленты «Все теги» (got {win._panel_title.text()!r})",
)

# поиск вытесняет тег
win.tag_panel.selectTag("Путешествие")
pump(0.2)
win.search.setText("x.jpg")
win._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)
check(win._current_tag == "", "поиск: выбор тега снят")
check(
    win.model.paths() == [xp],
    f"поиск нашёл x.jpg (got {win.model.paths()})",
)
win.search.setText("")
win._flush_search()  # поиск с паузой: выполнить сразу
pump(0.2)

# ============================================================ диалог тегов
win.tag_panel.selectTag("")
pump(0.1)
dlg = TagsDialog(win.catalog, [xp, yp], win)
check(
    {b.text(): b.checkState() for b in dlg._checks}
    == {
        "Избранное": Qt.CheckState.PartiallyChecked,  # только x.jpg (1 из 2)
        "Путешествие": Qt.CheckState.Checked,         # оба фото (2 из 2)
    },
    "диалог: галочка = всем, штрих = части выделенных",
)
dlg._checks[1].setCheckState(Qt.CheckState.Unchecked)  # снять «Путешествие» у обоих
dlg._new_edit.setText("Новый")
dlg.apply()
check(
    win.catalog.tags_for_photo(xp) == ["Избранное", "Новый"],
    f"диалог: новый тег добавлен (got {win.catalog.tags_for_photo(xp)})",
)
check(
    win.catalog.tags_for_photo(yp) == ["Новый"],
    f"диалог: снятый тег убран у обоих (got {win.catalog.tags_for_photo(yp)})",
)

# --- клик пользователя по чекбоксу должен применять тег --------------------
# Qt с tristate кликает по кругу Unchecked → Partial → Checked; штрих apply()
# игнорирует — тег «не применялся». Клик обязан быть «поставить/снять».
win.catalog.apply_tags([yp], add=["Путешествие"])  # вернуть тег y.jpg
dlg_click = TagsDialog(win.catalog, [yp], win)
box_ip = next(b for b in dlg_click._checks if b.text() == "Избранное")
check(
    box_ip.checkState() == Qt.CheckState.Unchecked,
    "диалог: у y.jpg нет «Избранное» — чекбокс пуст",
)
box_ip.click()  # один клик, как делает человек
check(
    box_ip.checkState() == Qt.CheckState.Checked,
    f"один клик: сразу галочка, не штрих (got {box_ip.checkState().name})",
)
dlg_click.accept()
dlg_click.apply()
check(
    win.catalog.tags_for_photo(yp) == ["Избранное", "Новый", "Путешествие"],
    f"клик + OK: тег применён (got {win.catalog.tags_for_photo(yp)})",
)
dlg_click2 = TagsDialog(win.catalog, [yp], win)
box_ip2 = next(b for b in dlg_click2._checks if b.text() == "Избранное")
box_ip2.click()  # снять
check(
    box_ip2.checkState() == Qt.CheckState.Unchecked,
    f"второй клик: галочка снимается (got {box_ip2.checkState().name})",
)
dlg_click2.accept()
dlg_click2.apply()
check(
    win.catalog.tags_for_photo(yp) == ["Новый", "Путешествие"],
    f"клик + OK: тег снят (got {win.catalog.tags_for_photo(yp)})",
)

# --- цветные иконки-ярлыки в панели тегов -----------------------------------
check(
    not win.tag_panel.tree.topLevelItem(0).icon(0).isNull(),
    "панель: у «Все теги» своя иконка",
)
check(
    not win.tag_panel.tree.topLevelItem(1).icon(0).isNull()
    and not win.tag_panel.tree.topLevelItem(2).icon(0).isNull(),
    "панель: у каждого тега цветной ярлык",
)
check(
    tag_color("Избранное") != tag_color("Путешествие"),
    "иконки: у разных тегов разный цвет",
)
check(
    tag_color("Избранное") == tag_color("Избранное"),
    "иконки: цвет тега стабилен",
)

# ============================================================ диалог тегов из окна
sel = win.grid.selectionModel()
row_x = win.model.photoRows()[win.model.paths().index(xp)]
idx = win.model.index(row_x, 0)
sel.select(idx, sel.SelectionFlag.ClearAndSelect | sel.SelectionFlag.Rows)
win.grid.setCurrentIndex(idx)
pump(0.1)
check(
    win._selected_photo_paths() == [xp],
    f"_selected_photo_paths: путь выделенного фото (got {win._selected_photo_paths()})",
)

opened = []
orig_exec = TagsDialog.exec


def fake_exec(self):
    opened.append(self)
    return QDialog.DialogCode.Accepted


TagsDialog.exec = fake_exec
try:
    win._tags_for_selected()
finally:
    TagsDialog.exec = orig_exec
check(len(opened) == 1, "меню: диалог тегов открыт")
if opened:
    check(
        opened[0]._paths == [xp],
        f"диалог получил выделенные пути (got {opened[0]._paths})",
    )

# без выделения — статус, без диалога
sel.clear()
pump(0.1)
opened.clear()
TagsDialog.exec = fake_exec
try:
    win._tags_for_selected()
finally:
    TagsDialog.exec = orig_exec
check(not opened, "без выделения диалог не открывается")
check(
    "выделите" in win.statusBar().currentMessage().lower(),
    f"статус подсказывает выделить фото (got {win.statusBar().currentMessage()!r})",
)

# удаление тега в панели чистит назначения и снимает активный ленточный тег
win.tag_panel.selectTag("Новый")
pump(0.2)
win.catalog.delete_tag("Новый")
win._on_tags_changed()
pump(0.2)
check(win._current_tag == "", "удаление активного тега: лента возвращена")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
