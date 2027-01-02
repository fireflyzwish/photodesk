"""Автоматическое переписывание путей в кэше дубликатов при переносе/скане."""

from __future__ import annotations

from pathlib import Path

from app.catalog import Catalog


def _add(cat: Catalog, path: str, size: int = 10, mtime: int = 100):
    folder = str(Path(path).parent)
    cat.upsert_photos([{
        "path": path, "folder": folder, "name": Path(path).name,
        "size": size, "mtime": mtime,
    }])


def _cache_rows(cat: Catalog, kind: str) -> list[list[str]]:
    loaded = cat.load_duplicate_cache(None, 16, True, cat.scope_signature(None), allow_stale=True)
    assert loaded is not None
    exact, similar, _features, _scores = loaded
    return exact if kind == "exact" else similar


def test_move_photos_rewrites_duplicate_cache_paths(tmp_path: Path):
    cat = Catalog(tmp_path / "catalog.db", similarity_path=tmp_path / "sim.db")
    old1 = "/lib/from/a.jpg"
    old2 = "/lib/from/b.jpg"
    old3 = "/lib/other/z.jpg"
    _add(cat, old1, 10, 100)
    _add(cat, old2, 10, 100)
    _add(cat, old3, 20, 200)
    cat.save_duplicate_cache(
        None, 16, True, cat.scope_signature(None),
        [[old1, old2]], [[old1, old2, old3]], [90.0],
    )

    new1 = "/lib/all/a_new.jpg"
    cat.move_photos([(old1, new1)])

    assert _cache_rows(cat, "exact") == [[new1, old2]]
    assert _cache_rows(cat, "similar") == [[new1, old2, old3]]
    # подпись области не изменилась (тот же размер/mtime/количество) — кэш
    # остаётся актуальным, но уже с новым путём
    assert cat.load_duplicate_cache(None, 16, True, cat.scope_signature(None)) is not None


def test_scan_external_move_rewrites_duplicate_cache_paths(tmp_path: Path):
    cat = Catalog(tmp_path / "catalog.db", similarity_path=tmp_path / "sim.db")
    old = "/lib/from/a.jpg"
    keep = "/lib/from/keep.jpg"
    _add(cat, old, 111, 222)
    _add(cat, keep, 333, 444)
    cat.save_duplicate_cache(
        None, 16, True, cat.scope_signature(None),
        [], [[old, keep]], [88.0],
    )

    track: dict[str, list] = {"removed": [], "added": []}
    cat.sync_folder("/lib/from", [{
        "path": keep, "folder": "/lib/from", "name": "keep.jpg",
        "size": 333, "mtime": 444,
    }], track_moves=track)
    new = "/lib/to/renamed.jpg"
    cat.sync_folder("/lib/to", [{
        "path": new, "folder": "/lib/to", "name": "renamed.jpg",
        "size": 111, "mtime": 222,
    }], track_moves=track)

    mapping = cat.reconcile_moved_paths(track["removed"], track["added"])
    assert mapping == {old: new}
    assert _cache_rows(cat, "similar") == [[new, keep]]


def test_reconcile_skips_ambiguous_same_size_mtime(tmp_path: Path):
    cat = Catalog(tmp_path / "catalog.db", similarity_path=tmp_path / "sim.db")
    old1, old2 = "/lib/from/a.jpg", "/lib/from/b.jpg"
    keep = "/lib/from/keep.jpg"
    _add(cat, old1, 111, 222)
    _add(cat, old2, 111, 222)
    _add(cat, keep, 333, 444)
    cat.save_duplicate_cache(
        None, 16, True, cat.scope_signature(None),
        [], [[old1, keep]], [80.0],
    )
    track: dict[str, list] = {"removed": [], "added": []}
    cat.sync_folder("/lib/from", [{
        "path": keep, "folder": "/lib/from", "name": "keep.jpg",
        "size": 333, "mtime": 444,
    }], track_moves=track)
    new = "/lib/to/new.jpg"
    cat.sync_folder("/lib/to", [{
        "path": new, "folder": "/lib/to", "name": "new.jpg",
        "size": 111, "mtime": 222,
    }], track_moves=track)

    assert cat.reconcile_moved_paths(track["removed"], track["added"]) == {}
    # неоднозначную пару не переписываем — старый путь остаётся как был
    assert _cache_rows(cat, "similar") == [[old1, keep]]
