"""Закрытие главного окна во время скана не должно ронять процесс.

Регрессия: ``Worker._scan`` выполнялся в QThread, ``quit()`` не прерывает уже
запущенный слот, поэтому поток переживал окно, QThread уничтожался работающим
и Qt аварийно завершал процесс::

    QThread: Destroyed while thread '' is still running
    IOT instruction (core dumped)

Скрипт подменяет скан на медленный и закрывает окно, пока он ещё идёт.
"""

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.workers as workers_mod  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

SCAN_STEPS = 400
SCAN_STEP_S = 0.01


def _slow_scan(self, root, full):
    """Долгий скан, который обязан отмениться при shutdown воркера."""
    root = os.path.normpath(root)
    with self._cancel_lock:
        self._cancel_scan.discard(root)
        self._active_scans.add(root)
    self.progress.emit(f"Медленный скан: {root}")
    try:
        for _ in range(SCAN_STEPS):
            with self._cancel_lock:
                if self._shutdown or root in self._cancel_scan:
                    self.scanCancelled.emit(root)
                    return
            time.sleep(SCAN_STEP_S)
    finally:
        with self._cancel_lock:
            self._active_scans.discard(root)


def main() -> int:
    workers_mod.Worker._scan = _slow_scan

    data_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd() / "_worker_shutdown_data"
    root = data_dir / "root"
    root.mkdir(parents=True, exist_ok=True)

    app = QApplication([])
    win = MainWindow(data_dir)
    win.catalog.add_root(str(root), "always")
    win.show()

    state = {"cancelled": []}
    win._worker.scanCancelled.connect(lambda p: state["cancelled"].append(p))

    QTimer.singleShot(100, lambda: win._scan_root(str(root), full=True, select=False))
    QTimer.singleShot(500, win.close)
    QTimer.singleShot(900, app.quit)

    rc = app.exec()
    if rc != 0:
        print(f"FAIL: exec rc={rc}")
        return 1
    assert win._worker._shutdown, "воркер не получил shutdown"
    print(f"OK: окно закрыто во время скана, exec rc={rc}, отменено={len(state['cancelled'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
