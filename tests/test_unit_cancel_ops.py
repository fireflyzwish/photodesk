"""Честная отмена длительных операций: оптимизация, сброс кэша, превью видео."""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402


def _catalog(tmp_path: Path) -> Catalog:
    cat = Catalog(tmp_path / "catalog.db")
    cat.upsert_photos([
        {"path": f"/lib/p{i}.jpg", "folder": "/lib", "name": f"p{i}.jpg",
         "size": 1, "mtime": 1}
        for i in range(20)
    ])
    cat.populate_fts()
    return cat


def test_optimize_cancelled_before_start_changes_nothing(tmp_path):
    cat = _catalog(tmp_path)
    stages = []
    assert cat.optimize(cancel=lambda: True, on_stage=stages.append) is False
    assert stages == []  # до первого этапа дело не дошло

    conn = sqlite3.connect(tmp_path / "catalog.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM photos_fts").fetchone()[0] == 20
    finally:
        conn.close()


def test_optimize_runs_to_completion_and_rebuilds_fts(tmp_path):
    cat = _catalog(tmp_path)
    stages = []
    assert cat.optimize(on_stage=stages.append) is True
    assert stages[-1] == "fts"
    conn = sqlite3.connect(tmp_path / "catalog.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM photos_fts").fetchone()[0] == 20
    finally:
        conn.close()


def _fill_duplicate_cache(cat: Catalog, rows: int) -> Path:
    """Набить similarity.db напрямую: DELETE должен успеть прерваться."""
    sim = Path(cat.similarity_path)
    conn = sqlite3.connect(sim)
    try:
        conn.executemany(
            "INSERT INTO duplicate_cache_groups"
            "(scope,threshold,features_on,kind,group_id,path,similarity) "
            "VALUES('',90,1,'exact',?,?,NULL)",
            [(i // 2, f"/lib/p{i}.jpg") for i in range(rows)],
        )
        conn.commit()
    finally:
        conn.close()
    return sim


def _cache_rows(sim: Path) -> int:
    conn = sqlite3.connect(sim)
    try:
        return conn.execute("SELECT COUNT(*) FROM duplicate_cache_groups").fetchone()[0]
    finally:
        conn.close()


def test_clear_duplicate_cache_cancelled_before_start(tmp_path):
    cat = _catalog(tmp_path)
    sim = _fill_duplicate_cache(cat, 100)
    assert cat.clear_duplicate_cache(cancel=lambda: True) is False
    assert _cache_rows(sim) == 100


def test_optimize_cancelled_between_stages_keeps_db_intact(tmp_path):
    cat = _catalog(tmp_path)
    seen_stages = []

    def on_stage(name: str):
        seen_stages.append(name)

    def cancel() -> bool:
        # отменяем после того, как similarity.db уже перевакуумирована:
        # каталог ещё не трогали, база обязана остаться целой
        return seen_stages.count("vacuum") >= 1

    assert cat.optimize(cancel=cancel, on_stage=on_stage) is False
    assert seen_stages == ["checkpoint", "vacuum"]

    conn = sqlite3.connect(tmp_path / "catalog.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 20
        assert conn.execute("SELECT COUNT(*) FROM photos_fts").fetchone()[0] == 20
    finally:
        conn.close()


def test_clear_duplicate_cache_without_cancel_removes_everything(tmp_path):
    cat = _catalog(tmp_path)
    sim = _fill_duplicate_cache(cat, 1000)
    assert cat.clear_duplicate_cache() is True
    assert _cache_rows(sim) == 0


def test_regen_video_previews_stops_between_chunks(tmp_path):
    from app.main_window import MainWindow

    cat = _catalog(tmp_path)
    videos = []
    for i in range(1200):
        p = tmp_path / f"v{i}.mp4"
        p.write_bytes(b"x")
        videos.append((str(p), None))
    # без файлов превью: проверяем именно остановку по чанкам
    cat.video_photo_paths = lambda: videos  # type: ignore[method-assign]

    stub = type("Stub", (), {"catalog": cat})()
    seen = []

    def cancel() -> bool:
        return len(seen) >= 1  # отменяем после первой пачки (500)

    done = MainWindow._regen_video_previews(stub, lambda d, t: seen.append(d), cancel=cancel)
    assert done == 500
    assert seen == [500]


def test_regen_video_previews_without_cancel_processes_all(tmp_path):
    from app.main_window import MainWindow

    cat = _catalog(tmp_path)
    videos = [(str(tmp_path / f"v{i}.mp4"), None) for i in range(1200)]
    cat.video_photo_paths = lambda: videos  # type: ignore[method-assign]

    stub = type("Stub", (), {"catalog": cat})()
    seen = []
    done = MainWindow._regen_video_previews(stub, lambda d, t: seen.append(d))
    assert done == 1200
    assert seen[-1] == 1200


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
