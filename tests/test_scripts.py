"""Прогон legacy-интеграционных скриптов в отдельных процессах.

Большинство этих файлов исторически имеют module-level состояние и ``sys.exit``.
Запуск подпроцессом изолирует их от основного pytest-сеанса и от пользовательских
настроек (``PHOTODESK_CONFIG``).
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Explicit manifest: adding a new legacy script is a conscious decision.
# Legacy scripts are executed as subprocesses; real unit tests live in
# tests/test_unit_*.py and are collected normally.
SCRIPT_NAMES = [
    "test_autoscan.py",
    "test_autoscan_ui.py",
    "test_context_menu.py",
    "test_dragdrop_ui.py",
    "test_duplicates.py",
    "test_edits.py",
    "test_empty_dirs.py",
    "test_feed_view.py",
    "test_fetch_more.py",
    "test_hash_lifecycle.py",
    "test_library_bar.py",
    "test_mainwindow_edit.py",
    "test_migration.py",
    "test_move_photos.py",
    "test_op_error_dialog.py",
    "test_page_edits.py",
    "test_progress_cancel.py",
    "test_pytest_extended.py",
    "test_pytest_smoke.py",
    "test_regen_video_previews.py",
    "test_sections.py",
    "test_smoke_db.py",
    "test_tags.py",
    "test_theme_menu.py",
    "test_thumbs.py",
    "test_tree_debug.py",
    "test_tree_empty.py",
    "test_worker_shutdown.py",
]
SCRIPTS = [ROOT / "tests" / name for name in SCRIPT_NAMES]

pytestmark = pytest.mark.integration


def _pytest_style(script: Path) -> bool:
    text = script.read_text(encoding="utf-8", errors="replace")
    if re.search(r"^(sys\.exit|if __name__)", text, re.M):
        return False
    return bool(re.search(r"^def test_", text, re.M))


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script(script: Path, tmp_path):
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(ROOT)
    # интеграционные скрипты не должны менять пользовательские настройки
    env["PHOTODESK_CONFIG"] = str(tmp_path / "photodesk.ini")
    if _pytest_style(script):
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(script)]
    else:
        cmd = [sys.executable, str(script)]
    res = subprocess.run(
        cmd,
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert res.returncode == 0, (
        f"{script.name} failed (rc={res.returncode})\n"
        f"STDOUT:\n{res.stdout[-2000:]}\nSTDERR:\n{res.stderr[-2000:]}"
    )
