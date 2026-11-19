"""Жизненный цикл фонового хеширования и его строки в очереди задач.

Проверяем, что служба реально завершается (а не только перестаёт отдавать
прогресс), что отмена останавливает поток быстро, и что задача «Хеширование»
исчезает из очереди и при успехе, и при отмене.
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_tmp_home = Path(tempfile.mkdtemp(prefix="pd_hl_"))
os.environ.setdefault("PHOTODESK_HOME", str(_tmp_home))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.hashservice as hs
from app.main_window import MainWindow
from PIL import Image
from PySide6.QtWidgets import QApplication

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def make_photos(folder: Path, count: int, start: int = 0) -> list[dict]:
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(start, start + count):
        p = folder / f"p{i:04d}.jpg"
        if not p.exists():
            Image.new("RGB", (64, 48), (i % 255, 30, 70)).save(p, "JPEG", quality=80)
        rows.append({"path": str(p), "folder": str(folder), "name": p.name,
                     "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)})
    return rows


def pump(app, seconds: float, condition=None):
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        app.processEvents()
        if condition is not None and condition():
            return time.monotonic() - t0
        time.sleep(0.01)
    return time.monotonic() - t0


def slow_dhash(path):
    time.sleep(0.05)
    return 0


def slow_sha(path):
    time.sleep(0.05)
    return "0" * 64


app = QApplication.instance() or QApplication([])
tmp = Path(tempfile.mkdtemp(prefix="pd_hl_"))
src = tmp / "photos"
win = MainWindow(tmp / "data")
win.catalog.upsert_photos(make_photos(src, 200))
win.show()
app.processEvents()

# --- отмена: поток обязан остановиться быстро и без «idle» ---
real_dhash, real_sha = hs.dhash_file, hs.sha256_file
hs.dhash_file, hs.sha256_file = slow_dhash, slow_sha
states = []
try:
    win._maybe_start_hashing()
    app.processEvents()
    check("hash" in win._task_queue._tasks, "задача «Хеширование» появилась в очереди")
    win._hash_svc.stateChanged.connect(states.append)
    pump(app, 0.4)
    check(win._hash_svc.running, "служба действительно хеширует")

    t0 = time.monotonic()
    win._hash_svc.stop_and_wait(5.0)
    stop_time = time.monotonic() - t0
    check(stop_time < 2.0, f"поток остановлен за {stop_time:.2f} с")
    check(not win._hash_svc.running, "служба не считается работающей")
    check(not win._hash_svc._thread.is_alive(), "поток хеширования реально вышел")

    win._on_task_cancelled("hash")
    pump(app, 0.3)
    check("hash" not in win._task_queue._tasks, "задача снята из очереди после отмены")
    check("idle" not in states, f"после отмены не приходит ложный «idle»: {states}")
    check(win.catalog.hash_pending_count() > 0, "отмена оставила файлы нехешированными")
finally:
    hs.dhash_file, hs.sha256_file = real_dhash, real_sha

# --- обычный проход: доходит до конца и сам убирает задачу ---
win._hash_cancel_requested = False
win._maybe_start_hashing()
app.processEvents()
check("hash" in win._task_queue._tasks, "повторный запуск снова показал задачу")

pump(app, 60, condition=lambda: not win._hash_svc.running
     and win.catalog.hash_pending_count() == 0)
pump(app, 0.3)
check(win.catalog.hash_pending_count() == 0, "все файлы захешированы")
check(not win._hash_svc.running, "служба завершилась сама")
check("hash" not in win._task_queue._tasks, "задача снята после успешного завершения")
check(bool(win._last_hash_done), f"время завершения записано: {win._last_hash_done!r}")

win.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
