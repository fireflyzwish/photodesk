"""«Обновить превью видео»: операция завершается, а не висит вечно.

Регрессия: ветка ``regen_video`` в ``_run_with_progress`` запускала ещё один
поток и затем крутила ``while ... .isSignalConnected:`` — истинное всегда,
потому что это метод, а не вызов. Диалог прогресса не закрывался никогда.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_tmp_home = Path(tempfile.mkdtemp(prefix="pd_rg_"))
os.environ.setdefault("PHOTODESK_HOME", str(_tmp_home))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main_window import MainWindow
from PySide6.QtWidgets import QApplication, QMessageBox

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_rg_"))
src = tmp / "photos"
src.mkdir()
video = src / "clip.mp4"
video.write_bytes(b"fake video")
thumb = tmp / "thumbs" / "clip.jpg"
thumb.parent.mkdir(parents=True)
thumb.write_bytes(b"fake thumb")

win = MainWindow(tmp / "data")
win.catalog.upsert_photos([
    {"path": str(video), "folder": str(src), "name": "clip.mp4",
     "size": video.stat().st_size, "mtime": int(video.stat().st_mtime)},
])
win.catalog.update_photo_meta(str(video), 0, 0, None, str(thumb))
check(win.catalog.video_photo_paths() == [(str(video), str(thumb))], "видео и превью в базе")

# Отказ: ничего не запускается и не удаляется
_orig_question = QMessageBox.question
try:
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.No)
    win._run_with_progress("regen_video", None, "Обновление превью видео")
    check(getattr(win, "_op_thread", None) is None, "отказ: фоновый поток не запущен")
    check(thumb.exists(), "отказ: превью не удалено")
finally:
    QMessageBox.question = _orig_question

# Согласие: операция завершается за секунды (раньше висела навсегда)
try:
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)
    t0 = time.monotonic()
    win._run_with_progress("regen_video", None, "Обновление превью видео")
    check(getattr(win, "_op_thread", None) is not None, "поток операции запущен")
    check("op_regen_video" in win._task_queue._tasks, "операция видна в очереди задач")
    while getattr(win, "_op_thread", None) is not None and time.monotonic() - t0 < 15:
        app.processEvents()
        time.sleep(0.01)
    elapsed = time.monotonic() - t0
finally:
    QMessageBox.question = _orig_question

check(getattr(win, "_op_thread", None) is None, "поток операции завершился")
check(elapsed < 5, f"операция завершилась за {elapsed:.2f} с")
check(not thumb.exists(), "файл старого превью удалён")
check(win.catalog.video_photo_paths() == [(str(video), None)], "thumb в базе сброшен")
check("Пересчитано превью: 1" in win.statusBar().currentMessage(), "итог показан в статус-баре")

win.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
