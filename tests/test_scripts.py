"""Прогон существующих интеграционных скриптов как подпроцессов.

Сами скрипты остаются автономными (с sys.exit), но этот модуль позволяет
запускать их через pytest и получать pass/fail в CI.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted((ROOT / "tests").glob("test_*.py"))


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script(script: Path, tmp_path):
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(ROOT)
    # интеграционные скрипты не должны менять пользовательские настройки
    env["PHOTODESK_CONFIG"] = str(tmp_path / "photodesk.ini")
    res = subprocess.run(
        [sys.executable, str(script)],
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