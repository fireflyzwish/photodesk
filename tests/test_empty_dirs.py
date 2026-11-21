"""Удаление пустых директорий: fsutil, drop_folders, меню «Сервис»,
автоочистка опустевших папок после операций приложения."""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main_window as mw
from app import fsutil
from app.catalog import Catalog
from app.main_window import MainWindow
from PIL import Image

ok = True


def wait_operation(win, timeout: float = 10.0):
    """Дождаться завершения фоновой операции, прокачивая события UI."""
    started = time.monotonic()
    while getattr(win, "_op_thread", None) is not None and time.monotonic() - started < timeout:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_dirs_"))

# --- fsutil.remove_empty_dirs --------------------------------------------
root = tmp / "root"
(root / "a" / "b").mkdir(parents=True)          # цепочка пустых папок
(root / "lonely").mkdir()                       # одиночная пустая
(root / "keep" / "sub").mkdir(parents=True)
(root / "keep" / "sub" / "photo.jpg").write_bytes(b"x")
(root / "withfile").mkdir()
(root / "withfile" / "note.txt").write_text("hi")

removed, failed = fsutil.remove_empty_dirs([str(root)])
check(not (root / "a").exists(), "цепочка a/b удалена полностью")
check(not (root / "lonely").exists(), "одиночная пустая папка удалена")
check((root / "keep" / "sub").exists(), "папка с фото сохранена")
check((root / "withfile").exists(), "папка с текстовым файлом сохранена")
check(root.exists(), "корень не удалён")
check(not failed, "список ошибок пуст")

removed2, failed2 = fsutil.remove_empty_dirs([str(tmp / "no_such_root")])
check(removed2 == [] and failed2 == [], "несуществующий корень игнорируется")

# --- fsutil.remove_empty_parents (автоочистка после операций) --------------
p_root = tmp / "proot"
(p_root / "g1" / "mover").mkdir(parents=True)     # цепочка: обе пустые
(p_root / "keep" / "f.jpg").parent.mkdir(parents=True)
(p_root / "keep" / "f.jpg").write_bytes(b"x")
(p_root / "g2").mkdir()
(p_root / "g2" / "z.txt").write_text("z")
outside = tmp / "outside_empty"
outside.mkdir()

removed_p, failed_p = fsutil.remove_empty_parents(
    [
        str(p_root / "g1" / "mover"),
        str(p_root / "g2"),          # непустая — не удаляется
        str(p_root / "keep"),        # с файлом — не удаляется
        str(p_root),                 # сам корень — не удаляется
        str(outside),                # вне корней — не трогается
    ],
    [str(p_root)],
)
check(not (p_root / "g1").exists(), "remove_empty_parents: цепочка g1/mover удалена")
check((p_root / "g2").exists(), "папка с файлом сохранена")
check((p_root / "keep").exists(), "папка с фото сохранена")
check(p_root.exists(), "корень не удалён")
check(outside.exists(), "путь вне корней не тронут")
check(
    {os.path.normpath(p) for p in removed_p}
    == {
        os.path.normpath(str(p_root / "g1" / "mover")),
        os.path.normpath(str(p_root / "g1")),
    },
    "удалённые пути: mover и его пустой предок g1",
)
check(not failed_p, "remove_empty_parents: без ошибок")

# --- catalog.drop_folders -------------------------------------------------
cat = Catalog(tmp / "cat.db")
cat.add_root(str(root))
cat.replace_root_scan(str(root), {str(root): 1, str(root / "ghost"): 0})
cat.upsert_photos([
    {"path": str(root / "photo.jpg"), "folder": str(root), "name": "photo.jpg",
     "size": 10, "mtime": 100},
])
n = cat.drop_folders([str(root / "ghost")])
check(n == 1, "drop_folders удалил одну строку папки")
paths = [f["path"] for f in cat.get_folders()]
check(str(root / "ghost") not in paths, "папка исчезла из базы")
check(str(root) in paths, "другие папки не тронуты")
check(cat.drop_folders([]) == 0, "пустой список — no-op")

n2 = cat.drop_folders([str(root)])
check(n2 == 1, "drop_folders удаляет папку, у которой есть фото")
check(cat.get_photos(str(root)) == [], "фото удалённой папки вычищены из базы")

# --- пункт меню «Сервис» → «Удаление пустых директорий» -------------------
src = tmp / "photos"
src.mkdir()
img = src / "p.jpg"
Image.new("RGB", (32, 24), (5, 200, 5)).save(img, "JPEG", quality=90)
(src / "empty1").mkdir()
(src / "deep" / "deep2").mkdir(parents=True)

w = MainWindow(tmp / "data")
w.catalog.add_root(str(src))
w.catalog.upsert_photos([
    {"path": str(img), "folder": str(src), "name": "p.jpg",
     "size": img.stat().st_size, "mtime": int(img.stat().st_mtime)},
])
w.catalog.replace_root_scan(str(src), {str(src): 1, str(src / "empty1"): 0})

# действие есть в меню «Сервис»
service = next(
    a.menu() for a in w.menuBar().actions() if a.text() == "Сервис"
)
def _menu_titles(menu):
    out = [a.text() for a in menu.actions() if a.text()]
    for a in menu.actions():
        if a.menu() is not None:
            out.extend(_menu_titles(a.menu()))
    return out
titles = _menu_titles(service)
check("Удаление пустых директорий…" in titles, "пункт есть в меню «Сервис»")

# отказ в диалоге — ничего не удаляется
orig_question = mw.QMessageBox.question
mw.QMessageBox.question = staticmethod(
    lambda *args, **kwargs: mw.QMessageBox.StandardButton.No
)
try:
    w._cleanup_empty_dirs()
finally:
    pass
check((src / "empty1").exists(), "«Нет» в диалоге — папки не тронуты")
check((src / "deep").exists(), "«Нет» — вложенная цепочка не тронута")

# согласие — пустые папки удаляются, показывается итоговое окно-отчёт
mw.QMessageBox.question = staticmethod(
    lambda *args, **kwargs: mw.QMessageBox.StandardButton.Yes
)
reports = []
orig_exec = mw.CleanupReportDialog.exec


def fake_exec(self):
    reports.append(self)
    return 1


mw.CleanupReportDialog.exec = fake_exec
try:
    w._cleanup_empty_dirs()
    check("op_cleanup_empty" in w._task_queue._tasks, "операция видна в очереди задач")
    check(
        not [d for d in w.findChildren(QDialog) if d.isVisible() and d.isModal()],
        "интерфейс не заблокирован модальным диалогом",
    )
    wait_operation(w)
finally:
    mw.QMessageBox.question = orig_question
    mw.CleanupReportDialog.exec = orig_exec
check(not (src / "empty1").exists(), "одиночная пустая папка удалена")
check(not (src / "deep").exists(), "вложенная цепочка удалена целиком")
check((src / "p.jpg").exists(), "файл не тронут")
check(src.exists(), "корень с фото остался")
check(
    w.statusBar().currentMessage().startswith("Удалено пустых папок: 3"),
    "статус сообщает: удалено 3 папки",
)
check(len(reports) == 1, f"показано итоговое окно-отчёт (got {len(reports)})")
if reports:
    rep = reports[0]
    check(
        {os.path.normpath(p) for p in rep._removed}
        == {
            os.path.normpath(str(src / "empty1")),
            os.path.normpath(str(src / "deep")),
            os.path.normpath(str(src / "deep" / "deep2")),
        },
        f"отчёт: 3 удалённые папки (got {rep._removed})",
    )
    check(not rep._failed, "отчёт: список ошибок пуст")
    check(
        "Удалено пустых папок: 3" in rep._summary_lbl.text(),
        f"отчёт: сводка (got {rep._summary_lbl.text()!r})",
    )

# окно-отчёта: пустой результат и ошибки удаления
dlg_empty = mw.CleanupReportDialog([], [])
check(
    "не найдено" in dlg_empty._summary_lbl.text(),
    f"отчёт без удалённых: «Пустых папок не найдено» (got {dlg_empty._summary_lbl.text()!r})",
)
dlg_fail = mw.CleanupReportDialog([str(src / "x")], [str(src / "y")])
check(
    dlg_fail._removed == [str(src / "x")] and dlg_fail._failed == [str(src / "y")],
    "отчёт хранит списки удалённых и неудалённых",
)
check(
    "Не удалось удалить: 1" in dlg_fail._summary_lbl.text(),
    f"отчёт: сводка с ошибками (got {dlg_fail._summary_lbl.text()!r})",
)
folders = [f["path"] for f in w.catalog.get_folders()]
check(str(src) in folders, "папка с фото сохранена в базе")
check(str(src / "empty1") not in folders, "удалённая папка вычищена из базы")

# --- автоочистка после drag&drop-перемещения («папка опустела») ------------


def pump(seconds: float):
    """Прокрутить event loop указанный интервал."""
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


mover = src / "g1" / "mover"
target = src / "target"
mover.mkdir(parents=True)
target.mkdir()
m1 = mover / "m1.jpg"
m2 = mover / "m2.jpg"
Image.new("RGB", (32, 24), (200, 0, 0)).save(m1, "JPEG", quality=90)
Image.new("RGB", (32, 24), (0, 200, 0)).save(m2, "JPEG", quality=90)
t0 = target / "t0.jpg"
Image.new("RGB", (32, 24), (0, 0, 200)).save(t0, "JPEG", quality=90)

w.catalog.replace_root_scan(
    str(src),
    {str(src): 1, str(src / "g1"): 0, str(mover): 2, str(target): 1},
)
w.catalog.upsert_photos(
    [
        {
            "path": str(p),
            "folder": str(mover),
            "name": p.name,
            "size": p.stat().st_size,
            "mtime": int(p.stat().st_mtime),
        }
        for p in (m1, m2)
    ]
    + [
        {
            "path": str(t0),
            "folder": str(target),
            "name": "t0.jpg",
            "size": t0.stat().st_size,
            "mtime": int(t0.stat().st_mtime),
        }
    ]
)

# сделать mover текущей папкой (пользователь смотрит именно её)
w._on_folder_selected(os.path.normpath(str(mover)))
pump(3.0)
check(w._current_folder == os.path.normpath(str(mover)), "mover — текущая папка")

# перетащить оба фото из mover в target — mover опустела
w._on_files_dropped([str(m1), str(m2)], str(target))
pump(0.3)

check(not mover.exists(), "опустевшая папка удалена с диска")
check(not (src / "g1").exists(), "пустой родитель g1 удалён цепочкой")
check(
    (target / "m1.jpg").exists() and (target / "m2.jpg").exists(),
    "файлы перемещены в цель",
)
check((target / "t0.jpg").exists(), "файлы цели не тронут")
folders_now = [f["path"] for f in w.catalog.get_folders()]
check(os.path.normpath(str(mover)) not in folders_now, "папка вычищена из базы")
check(os.path.normpath(str(target)) in folders_now, "целевая папка в базе")
status = w.statusBar().currentMessage()
check(
    "Перемещено в «target»: 2" in status and "удалено пустых папок: 2" in status,
    f"статус сообщает о перемещении и очистке (got {status!r})",
)
check(w._current_folder is None, "текущая папка удалена — показан обзор")

w.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
