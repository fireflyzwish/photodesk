"""Зафиксированные параметры поиска, на которых получены лучшие результаты."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.duplicate_search import DEFAULT_KNN_K, DEFAULT_MAX_VERIFY_PAIRS  # noqa: E402
from app.hashing import DEFAULT_SIMILAR_THRESHOLD, similarity_pct  # noqa: E402
from app.search_controller import SEARCH_DEBOUNCE_MS  # noqa: E402


def test_baseline_search_defaults():
    assert DEFAULT_KNN_K == 30
    assert DEFAULT_MAX_VERIFY_PAIRS == 550_000
    assert DEFAULT_SIMILAR_THRESHOLD == 12
    assert round(similarity_pct(DEFAULT_SIMILAR_THRESHOLD)) == 81
    assert SEARCH_DEBOUNCE_MS == 2000


def test_launcher_enables_40m_ann_budget():
    launcher = Path(__file__).resolve().parent.parent / "run_ver9.sh"
    text = launcher.read_text(encoding="utf-8")
    assert "PHOTODESK_ANN_MAX_PAIRS=40000000" in text
