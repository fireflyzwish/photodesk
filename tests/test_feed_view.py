import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main_window as mw
from app.imaging import format_exif_dt, human_size, mtime_str
from app.main_window import MainWindow
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QListView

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


def make(path, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


tmp = Path(tempfile.mkdtemp(prefix="pd_feed_"))
src = tmp / "root"
make(src / "a.jpg", (10, 10, 10))
make(src / "child1" / "c1.jpg", (20, 20, 20))
make(src / "child1" / "deep" / "d.jpg", (30, 30, 30))
make(src / "child2" / "c2.jpg", (40, 40, 40))
(src / "empty").mkdir(parents=True, exist_ok=True)

app = QApplication.instance() or QApplication([])
win = MainWindow(tmp / "data")
win.show()
pump(3.0)

# ---------------------------------------------------------- открыть корень
win._scan_root(str(src), select=True)
pump(1.5)

# ------------------------------------------------- лента: прямые фото + секции
photos = win.model.paths()
sections = win.model.sections()
check(len(photos) == 4, f"лента = 4 фото (got {len(photos)})")
check(
    os.path.normpath(str(src / "a.jpg")) in photos,
    "прямое фото a.jpg присутствует",
)

# a.jpg (row 0) — фото без заголовка; child1 и child2 — секции (отдельные строки)
own_row = photos.index(os.path.normpath(str(src / "a.jpg")))
own_model_row = win.model.photoRows()[own_row]
check(
    win.model.kindAt(own_model_row) == "photo",
    "у прямого фото a.jpg стоит тип строки photo",
)

# секции теперь — отдельные полноширинные строки-заголовки
sec_by_name = {s["name"]: s for s in sections.values()}
check("child1" in sec_by_name, "child1 имеет секцию-заголовок")
check("child2" in sec_by_name, "child2 имеет секцию-заголовок")
s1 = sec_by_name.get("child1", {})
check(s1.get("count") == 2, f"счётчик child1 = поддерево 2 (got {s1.get('count')})")
s2 = sec_by_name.get("child2", {})
check(s2.get("count") == 1, f"счётчик child2 = 1 (got {s2.get('count')})")

# раскладка: есть строки-заголовки и пустые разделители между секциями
kinds = [win.model.kindAt(r) for r in range(win.model.rowCount())]
check(kinds.count("header") == 2, f"две строки-заголовка (got {kinds.count('header')})")
check(kinds.count("spacer") >= 1, f"есть пустые разделители (got {kinds.count('spacer')})")
# прямые фото текущей папки идут первыми, до первого заголовка
first_header = kinds.index("header")
check(
    own_model_row < first_header,
    "прямое фото a.jpg идёт до первой секции",
)

# ------------------------------------------------- поиск: группировка по папкам
win._on_search("c")
pump(3.0)
search_sections = win.model.sections()
search_photos = win.model.paths()
# поиск «c» находит c1.jpg, c2.jpg (и a.jpg? нет, «a» не содержит c)
check(len(search_photos) >= 2, f"поиск нашёл фото (got {len(search_photos)})")
folders_in_search = {
    os.path.dirname(p) for p in search_photos
}
check(len(search_sections) == len(folders_in_search),
      f"поиск: секция на каждую папку (got {len(search_sections)} vs {len(folders_in_search)})")
# каждая секция указывает на свою папку
sec_paths = {s["path"] for s in search_sections.values()}
check(sec_paths == folders_in_search, "секции поиска = папки результатов")

# ------------------------------------------------- клик по секции → проводник
captured = []


class FakeQProcess:
    @staticmethod
    def startDetached(prog, args):
        captured.append((prog, list(args)))
        return True


orig_qprocess = mw.QProcess
mw.QProcess = FakeQProcess
# эмитируем сигнал секции (как после клика по полосе заголовка)
target_path = s1["path"]
win.grid.sectionOpenRequested.emit(target_path)
check(
    any(prog in ("explorer.exe", "xdg-open") and target_path in args for prog, args in captured),
    "клик по секции открывает папку в проводнике",
)
mw.QProcess = orig_qprocess

# ------------------------------------- заголовок: hit-test (открыть в проводнике)
win.grid.viewport().grab()  # форсируем paint → заполняется _header_rects
delegate = win.grid._delegate
header_rects = delegate._header_rects
check(len(header_rects) > 0, f"после paint заголовки сохранены (got {len(header_rects)})")
# найти строку-заголовок child1
child1_header_row = next(
    (r for r in range(win.model.rowCount())
     if (win.model.sectionAt(r) or {}).get("name") == "child1"),
    None,
)
if child1_header_row is not None and child1_header_row in header_rects:
    r = header_rects[child1_header_row]
    center = r.center()
    check(delegate.headerHit(child1_header_row, center), "headerHit: точка внутри заголовка = True")
    check(
        not delegate.headerHit(child1_header_row, r.translated(0, 1000).center()),
        "headerHit: точка вне заголовка = False",
    )

# ------------------------------------------------- удаление в Корзину (Del)
win._on_search("")  # вернуться к папке
pump(3.0)
win._load_folder(str(src), scan=False)
pump(3.0)

# выбрать первое фото (a.jpg, первый photo-row)
sel = win.grid.selectionModel()
own_row0 = win.model.photoRows()[0]
idx0 = win.model.index(own_row0, 0)
sel.select(idx0, sel.SelectionFlag.ClearAndSelect | sel.SelectionFlag.Rows)
win.grid.setCurrentIndex(idx0)
pump(0.1)

a_path = os.path.normpath(str(src / "a.jpg"))
thumb_path = None
row = win.catalog._conn()
r = row.execute("SELECT thumb FROM photos WHERE path=?", (a_path,)).fetchone()
row.close()
thumb_path = r["thumb"] if r else None

# подменить: QMessageBox → Yes, move_to_recycle_bin → имитация (удалить файл)
answers = []
orig_question = mw.QMessageBox.question


def fake_question(*args, **kwargs):
    answers.append(args)
    return mw.QMessageBox.StandardButton.Yes


mw.QMessageBox.question = staticmethod(fake_question)

deleted = []


def fake_recycle(paths):
    # имитация: файлы перемещены (удалены) из папки
    for p in paths:
        if os.path.exists(p):
            os.remove(p)
            deleted.append(p)
    return list(paths), []


orig_recycle = mw.move_to_recycle_bin
mw.move_to_recycle_bin = fake_recycle

# статус-бар: перехватываем showMessage, т.к. фоновый автоскан может перетереть
status_msgs = []
orig_show = win.statusBar().showMessage


def spy_show(msg, *a, **k):
    status_msgs.append(str(msg))
    return orig_show(msg, *a, **k)


win.statusBar().showMessage = spy_show

win._delete_selected()
pump(3.0)

mw.QMessageBox.question = orig_question
mw.move_to_recycle_bin = orig_recycle

check(len(answers) == 1, "показано подтверждение удаления")
check(not os.path.exists(a_path), "файл a.jpg удалён из папки")
check(a_path in deleted, "move_to_recycle_bin получил путь a.jpg")

# в базе строки больше нет
row = win.catalog._conn()
n = row.execute("SELECT COUNT(*) AS n FROM photos WHERE path=?", (a_path,)).fetchone()["n"]
row.close()
check(n == 0, "строка фото удалена из каталога")

# модель перезагружена без a.jpg
now_photos = win.model.paths()
check(a_path not in now_photos, "модель перезагружена без a.jpg")
check(len(now_photos) == 3, f"осталось 3 фото (got {len(now_photos)})")

# кэш-миниатюра удалена (если была)
if thumb_path:
    check(not os.path.exists(thumb_path), "кэш-миниатюра удалена")

# статус-бар: сообщение о Корзине должно быть среди показанных
check(any("Корзину" in m for m in status_msgs), "статус о удалении показан")

# ------------------------------------------------- множественное выделение (клик)
# вернуться к полной ленте
win._load_folder(str(src), scan=False)
win.grid.doItemsLayout()  # offscreen: раскладка, чтобы rect'ы были валидны
pump(3.0)
rows = win.model.photoRows()
check(len(rows) == 3, f"после удаления 3 фото-строки (got {rows and len(rows)})")
selm = win.grid.selectionModel()
selm.clearSelection()
# левый клик / Ctrl+клик / Shift+клик: эмулируем через grid.mousePressEvent
from PySide6.QtCore import QEvent, QPointF
from PySide6.QtGui import QDropEvent as QtGuiQDropEvent
from PySide6.QtGui import QMouseEvent


def click_on(row, mods=Qt.KeyboardModifier.NoModifier):
    idx = win.model.index(row, 0)
    rect = win.grid.visualRect(idx)
    pos = QPointF(rect.center())
    hit = win.grid.indexAt(rect.center())
    # offscreen: клик должен попадать ровно в эту строку
    assert hit.isValid() and hit.row() == row, f"map {hit.row()} != {row}"
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        pos, pos, pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        mods,
    )
    win.grid.mousePressEvent(press)
    # обычный клик завершается на отпускании кнопки
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        pos, pos, pos,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        mods,
    )
    win.grid.mouseReleaseEvent(release)


def selected_count():
    return len({
        win.model.data(i, win.model.PathRole) for i in selm.selectedIndexes()
    })


# одиночный клик → выделен только этот файл
click_on(rows[0])
check(selected_count() == 1, f"одиночный клик выделяет 1 файл (got {selected_count()})")

# Ctrl+клик по второму → добавляет к выделению (множественное)
click_on(rows[1], Qt.KeyboardModifier.ControlModifier)
check(selected_count() == 2, f"Ctrl+клик добавляет второй (got {selected_count()})")

# Ctrl+клик по уже выделенному → снимает выделение
click_on(rows[0], Qt.KeyboardModifier.ControlModifier)
check(selected_count() == 1, f"Ctrl+клик снимает выделение (got {selected_count()})")

# одиночный клик по выделенному файлу → снять выделение (повторный клик)
click_on(rows[1])
check(selected_count() == 0, f"повторный клик снимает выделение (got {selected_count()})")

# Shift+клик от rows[1] к rows[2] → диапазон из двух
click_on(rows[1])
click_on(rows[2], Qt.KeyboardModifier.ShiftModifier)
check(selected_count() == 2, f"Shift+клик выделяет диапазон (got {selected_count()})")

# ------------------------------------------------- drag: mimeData = файлы выделенных
selm.clearSelection()
selm.select(win.model.index(rows[0], 0), selm.SelectionFlag.Select | selm.SelectionFlag.Rows)
selm.select(win.model.index(rows[1], 0), selm.SelectionFlag.Select | selm.SelectionFlag.Rows)
idxs = [i for i in selm.selectedIndexes() if win.model.kindAt(i.row()) == "photo"]
mime = win.model.mimeData(idxs)
check(mime.hasUrls(), "mimeData содержит URL файлов")
local_files = [u.toLocalFile() for u in mime.urls()]
check(len(local_files) == 2, f"mimeData = 2 файла выделенных фото (got {len(local_files)})")

# ------------------------- старт drag&drop: тянем с выделенного файла
import app.views.photo_grid as pg_mod

_real_qdrag = pg_mod.QDrag
created_drags = []


class FakeDrag:
    """Подмена QDrag: перехватываем mime/pixmap/exec без реального drag-цикла."""

    def __init__(self, parent):
        self.mime_data = None
        self.pixmap = None
        self.actions = None
        created_drags.append(self)

    def setMimeData(self, md):
        self.mime_data = md

    def setPixmap(self, pm):
        self.pixmap = pm

    def exec(self, actions):
        self.actions = actions
        return 0


pg_mod.QDrag = FakeDrag


def press_at(pos, buttons=Qt.MouseButton.LeftButton):
    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress, pos, pos, pos,
        Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier,
    )
    win.grid.mousePressEvent(ev)


def move_to(pos, buttons=Qt.MouseButton.LeftButton):
    ev = QMouseEvent(
        QEvent.Type.MouseMove, pos, pos, pos,
        Qt.MouseButton.NoButton, buttons, Qt.KeyboardModifier.NoModifier,
    )
    win.grid.mouseMoveEvent(ev)


def release_at(pos):
    ev = QMouseEvent(
        QEvent.Type.MouseButtonRelease, pos, pos, pos,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    win.grid.mouseReleaseEvent(ev)


# выделены rows[0] и rows[1] (см. выше) → протяжка с выделенного = drag
p0 = QPointF(win.grid.visualRect(win.model.index(rows[0], 0)).center())
press_at(p0)
move_to(p0 + QPointF(60, 0))
check(len(created_drags) == 1, f"с выделенного файла стартует drag (got {len(created_drags)})")
if created_drags:
    d = created_drags[0]
    drag_files = [u.toLocalFile() for u in d.mime_data.urls()] if d.mime_data else []
    check(
        len(drag_files) == 2,
        f"drag несёт 2 выделенных файла (got {len(drag_files)})",
    )
    check(
        d.actions is not None
        and bool(d.actions & Qt.DropAction.CopyAction)
        and bool(d.actions & Qt.DropAction.MoveAction),
        "drag поддерживает Copy и Move",
    )
    first_pm = win.model.data(win.model.index(rows[0], 0), win.model.PixmapRole)
    if first_pm is not None and not first_pm.isNull():
        check(d.pixmap is not None and not d.pixmap.isNull(), "drag имеет превью-пиктограмму")
release_at(p0 + QPointF(60, 0))
check(selected_count() == 2, f"после drag выделение из 2 файлов (got {selected_count()})")

# протяжка с НЕвыделенного файла: drag не стартует, выделение не трогаем
# (рамочное выделение мышью убрано — мультиселект только Ctrl/Shift)
selm.clearSelection()
p2 = QPointF(win.grid.visualRect(win.model.index(rows[2], 0)).center())
press_at(p2)
move_to(p2 + QPointF(60, 0))
check(len(created_drags) == 1, f"с невыделенного файла drag не стартует (got {len(created_drags)})")
release_at(p2 + QPointF(60, 0))
check(selected_count() == 0, f"протяжка с невыделенного файла ничего не выделяет (got {selected_count()})")
pg_mod.QDrag = _real_qdrag

# ------------------------- BUG-1: нативный selection rect отключён
check(
    win.grid.isSelectionRectVisible() is False,
    f"нативный selection rect в сетке отключён (got {win.grid.isSelectionRectVisible()})",
)

# перехватить нативные обработчики: super() внутри сетки ищет атрибуты
# QListView во время вызова — патч ловит именно fall-through в super()
_native_calls = []
_real_lv_press = QListView.mousePressEvent
_real_lv_move = QListView.mouseMoveEvent


def _rec_press(self, ev, _orig=_real_lv_press):
    if self is win.grid:
        _native_calls.append("press")
    return _orig(self, ev)


def _rec_move(self, ev, _orig=_real_lv_move):
    if self is win.grid:
        _native_calls.append("move")
    return _orig(self, ev)


QListView.mousePressEvent = _rec_press
QListView.mouseMoveEvent = _rec_move
try:
    # клик+протяжка со spacer-строки не должна доходить до нативного Qt
    spacer_rows = [
        r for r in range(win.model.rowCount()) if win.model.kindAt(r) == "spacer"
    ]
    check(bool(spacer_rows), "в модели есть spacer-строки")
    if spacer_rows:
        selm.clearSelection()
        p_sp = QPointF(
            win.grid.visualRect(win.model.index(spacer_rows[0], 0)).center()
        )
        press_at(p_sp)
        move_to(p_sp + QPointF(120, 90))
        check(
            len(_native_calls) == 0,
            f"spacer: press/протяжка не доходят до нативного Qt (got {_native_calls})",
        )
        check(
            selected_count() == 0,
            f"клик по spacer снимает выделение (got {selected_count()})",
        )
        release_at(p_sp + QPointF(120, 90))

    # клик+протяжка с пустого места сетки (ниже последней строки —
    # позиция детерминированная, не зависит от раскладки карточек)
    _native_calls.clear()
    selm.clearSelection()
    last_row = win.model.photoRows()[-1]
    below = win.grid.visualRect(win.model.index(last_row, 0)).bottom() + 80
    p_empty = QPointF(4, below)
    check(
        not win.grid.indexAt(p_empty.toPoint()).isValid(),
        "точка клика гарантированно пустая",
    )
    selm.select(
        win.model.index(win.model.photoRows()[0], 0),
        selm.SelectionFlag.Select | selm.SelectionFlag.Rows,
    )
    press_at(p_empty)
    move_to(p_empty + QPointF(150, -80))
    check(
        len(_native_calls) == 0,
        f"пустое место: press/протяжка не доходят до нативного Qt (got {_native_calls})",
    )
    check(
        selected_count() == 0,
        f"клик по пустому месту снимает выделение (got {selected_count()})",
    )
    release_at(p_empty + QPointF(150, -80))
finally:
    QListView.mousePressEvent = _real_lv_press
    QListView.mouseMoveEvent = _real_lv_move

# ------------------------- карточка: метаданные в две строки
i0 = win.model.index(rows[0], 0)
spec = win.model.data(i0, win.model.SpecRole) or ""
date = win.model.data(i0, win.model.DateRole) or ""
p0_photo = win.model.photoAt(rows[0])
check(bool(spec), "строка 1 (разрешение+размер) непустая")
check(bool(date), "строка 2 (метка времени) непустая")
if p0_photo.get("width"):
    check(
        spec == f"{p0_photo['width']}×{p0_photo['height']}  ·  {human_size(p0_photo['size'])}",
        f"строка 1 = разрешение · размер (got {spec!r})",
    )
else:
    check(spec == human_size(p0_photo["size"]), f"строка 1 = размер (got {spec!r})")
expected_date = format_exif_dt(p0_photo.get("exif_dt")) or mtime_str(p0_photo["mtime"])
check(date == expected_date, f"строка 2 = метка времени (got {date!r})")

# ------------------------- drop в дерево: файл переезжает в папку-цель
win._load_folder(str(src), scan=False)
pump(0.3)
rows = win.model.photoRows()
selm.clearSelection()
i_first = win.model.index(rows[0], 0)
selm.select(i_first, selm.SelectionFlag.Select | selm.SelectionFlag.Rows)
moved_src = win.model.data(i_first, win.model.PathRole)
target2 = src / "child2"
tree_item = next(
    (
        it for it in win.tree.materialize_all() or win.tree._iter_items()
        if os.path.normpath(str(it.data(0, Qt.ItemDataRole.UserRole)))
        == os.path.normpath(str(target2))
    ),
    None,
)
check(tree_item is not None, "папка child2 есть в дереве")
if tree_item is not None:
    # раскрыть все уровни дерева, чтобы элемент child2 был виден
    for it in win.tree.materialize_all() or win.tree._iter_items():
        it.setExpanded(True)
    pump(0.1)
    # выбранный файл не должен лежать в child2 (иначе перенос пропускается)
    check(
        os.path.normpath(os.path.dirname(moved_src)) != os.path.normpath(str(target2)),
        "перетаскиваемый файл лежит вне папки-цели",
    )
    drop_pos = win.tree.visualItemRect(tree_item).center()
    check(
        win.tree.itemAt(drop_pos) is tree_item,
        f"drop-позиция попадает в элемент child2 (got {win.tree.itemAt(drop_pos) is tree_item})",
    )
    md = win.model.mimeData([i_first])
    ev = QtGuiQDropEvent(
        QPointF(drop_pos),
        Qt.DropAction.MoveAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QEvent.Type.Drop,
    )
    win.tree.dropEvent(ev)
    dest = target2 / Path(moved_src).name
    check(dest.exists(), f"после drop файл лежит в child2 (got {dest.exists()})")
    check(not os.path.exists(moved_src), "исходный файл перемещён (не скопирован)")
    pump(0.3)
    check(
        os.path.normpath(str(dest)) in win.model.paths(),
        "лента обновлена после переноса в child2",
    )
    # регрессия BUG-2: строки каталога и счётчики пересчитаны
    child2_rows = win.catalog.get_photos(str(target2))
    child2_paths = {os.path.normpath(p["path"]) for p in child2_rows}
    check(
        os.path.normpath(str(dest)) in child2_paths,
        f"БД: строка перенесена в child2 (got {sorted(child2_paths)})",
    )
    src_paths_db = {
        os.path.normpath(p["path"]) for p in win.catalog.get_photos(str(src))
    }
    check(
        os.path.normpath(moved_src) not in src_paths_db,
        "БД: строка удалена из папки-источника",
    )
    counts = win.catalog.folder_counts_by_path([str(src), str(target2)])
    src_count = counts.get(os.path.normpath(str(src)))
    target_count = counts.get(os.path.normpath(str(target2)))
    check(
        src_count == len(src_paths_db),
        f"БД: счётчик папки-источника пересчитан (got {src_count}, rows {len(src_paths_db)})",
    )
    check(
        target_count == len(child2_paths),
        f"БД: счётчик child2 пересчитан (got {target_count}, rows {len(child2_paths)})",
    )

win.close()
print("ALL OK" if ok else "SOME FAILED", flush=True)
sys.exit(0 if ok else 1)
