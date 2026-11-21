"""Кнопка «Отмена» в диалоге длительной операции действительно отменяет.

Проверяем скан: пока `Worker._scan` выполняется, цикл событий потока воркера
занят, поэтому отмена обязана ставиться напрямую (без QueuedConnection),
иначе она применялась бы только после завершения скана.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# данные приложения — только во временной папке, не в ~/.photodesk
_tmp_home = Path(tempfile.mkdtemp(prefix="pd_pc_"))
os.environ.setdefault("PHOTODESK_HOME", str(_tmp_home))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.workers as workers_mod
from app.main_window import MainWindow
from PySide6.QtWidgets import QApplication, QDialog

ok = True
started: list[str] = []


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def fake_scan(self, root, full):
    """Медленный скан: отмена проверяется так же, как в настоящем ``_scan``."""
    root = os.path.normpath(root)
    started.append(root)
    with self._cancel_lock:
        self._cancel_scan.discard(root)
        self._active_scans.add(root)
    try:
        for _ in range(100):  # ~1 c
            with self._cancel_lock:
                if self._shutdown or root in self._cancel_scan:
                    self.scanCancelled.emit(root)
                    return
            time.sleep(0.01)
        self.folderScanned.emit(root, {root: 1})
        self.foldersScanned.emit(root, 1)
    finally:
        with self._cancel_lock:
            self._active_scans.discard(root)


def wait_op(win, timeout: float = 10.0) -> float:
    t0 = time.monotonic()
    while getattr(win, "_op_thread", None) is not None and time.monotonic() - t0 < timeout:
        app.processEvents()
        time.sleep(0.01)
    return time.monotonic() - t0


def modal_dialogs(win) -> list[QDialog]:
    """Операция не должна блокировать окно модальным диалогом."""
    return [d for d in win.findChildren(QDialog) if d.isVisible() and d.isModal()]


workers_mod.Worker._scan = fake_scan

app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_pc_"))
root_a = tmp / "a"
root_b = tmp / "b"
root_a.mkdir(parents=True, exist_ok=True)
root_b.mkdir(parents=True, exist_ok=True)

win = MainWindow(tmp / "data")
win.catalog.add_root(str(root_a), "always")
win.catalog.add_root(str(root_b), "always")
win.show()
app.processEvents()

# --- отмена во время скана ---
started.clear()
win._run_with_progress("scan", True, "Полное обновление базы")
for _ in range(20):
    app.processEvents()
    time.sleep(0.02)
check(not modal_dialogs(win), "интерфейс не заблокирован модальным диалогом")
row = win._task_queue._tasks.get("scan")
check(row is not None, "операция видна в очереди задач")
check(row is not None and row.cancel.isVisible(), "в строке очереди есть отмена")
if row is not None:
    row.cancel.click()

elapsed = wait_op(win)
check(elapsed < 5, f"операция завершилась после отмены за {elapsed:.2f} с")
check(not win._worker._active_scans, "скан в воркере реально остановлен")
check(not win._scanning_roots, "главное окно сняло флаг сканирования")
check("scan" not in win._task_queue._tasks, "строка скана убрана из очереди задач")
check(len(started) == 1, f"второй корень не запускался (запущено: {started})")
check("отменено" in win.statusBar().currentMessage(), "в статус-баре честное «отменено»")
check(not modal_dialogs(win), "после отмены окно остаётся доступным")

# --- обычный скан доходит до конца ---
started.clear()
win._run_with_progress("scan", True, "Полное обновление базы")
elapsed = wait_op(win, timeout=20)
check(elapsed < 15, f"полный скан двух корней завершился за {elapsed:.2f} с")
check(len(started) == 2, f"оба корня просканированы (запущено: {started})")
check(not win._scanning_roots, "после успешного скана флаги сняты")
check("scan" not in win._task_queue._tasks, "после успешного скана задача снята")

win.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
