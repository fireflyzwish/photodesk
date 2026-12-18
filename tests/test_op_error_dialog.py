"""Регрессия: ошибка фоновой операции показывает диалог «Ошибка».

Исторически в ``_run_with_progress`` локальная переменная потока ``t``
затеняла функцию перевода ``app.i18n.t``: на ветке ``finished_err``
вызов ``t('ui_72aecd9ad856', ...)`` падал с TypeError и диалог не
появлялся (в логе — «'_OpThread' object is not callable»). Поток
переименован в ``th`` (app/coordinators_tasks.py).
"""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_tmp_home = Path(tempfile.mkdtemp(prefix="pd_operr_"))
os.environ.setdefault("PHOTODESK_HOME", str(_tmp_home))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.i18n import t  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])

win = MainWindow(_tmp_home / "data")
captured: list[tuple] = []
_original_critical = QMessageBox.critical


def _fake_critical(parent, title, text, *args, **kwargs):
    captured.append((title, text))
    # реальный диалог не показываем — только фиксируем вызов


def boom(**kwargs):
    raise RuntimeError("boom-test")


try:
    win.catalog.optimize = boom
    QMessageBox.critical = staticmethod(_fake_critical)
    win._run_with_progress("optimize", None, "Тест-операция")

    deadline = time.monotonic() + 15.0
    while not captured and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.02)

    check(len(captured) == 1, f"диалог ошибки показан один раз (captured={len(captured)})")
    if captured:
        title, text = captured[0]
        check(title == t('ui_72aecd9ad856', "Ошибка"), f"заголовок переводится: {title!r}")
        check("boom-test" in text, f"сообщение содержит причину: {text!r}")
finally:
    QMessageBox.critical = staticmethod(_original_critical)
    win.close()

print("ALL OK" if ok else "FAILED", flush=True)
sys.exit(0 if ok else 1)
