"""Прогон существующих интеграционных скриптов как подпроцессов.

Скрипты, которые имеют ``sys.exit`` на верхнем уровне, запускаются напрямую.
Файлы с тестами pytest (но без верхнеуровневого выхода) запускаются через
pytest — иначе их ``def test_*`` только объявляются, и падения не видны.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted(
    p for p in (ROOT / "tests").glob("test_*.py")
    if p.name != "test_scripts.py" and not p.name.startswith("test_unit_")
)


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
