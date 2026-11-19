#!/usr/bin/env python3
"""Замеры производительности PhotoDesk на синтетической БД.

Запуск:
    python tools/benchmark.py --db /tmp/synth_100k.db [--root /synth/root1] [--out results.md]

Без UI: замеряет слой данных (Catalog + PhotoListModel). Цифры — для раздела
«Baseline» в beam.md. Не трогает рабочую БД.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import resource

from app.catalog import Catalog
from app.models import PhotoListModel


def _peak_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return rss / (1024 * 1024)
    return rss / 1024


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--root", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    db = Path(args.db)
    if not db.exists():
        print(f"БД не найдена: {db}", file=sys.stderr)
        sys.exit(1)

    sim = db.parent / "similarity" / (db.stem + "_similarity.db")
    catalog = Catalog(db, similarity_path=sim)

    # выбрать корневую папку с макс. числом фото
    if args.root:
        root = args.root
    else:
        rows = catalog._conn().execute(
            "SELECT path, photo_count FROM folders ORDER BY photo_count DESC LIMIT 1"
        ).fetchone()
        # _conn закрыт? _guard не обёртывает; закроем вручную
        root = rows[0] if rows else None

    print(f"БД: {db}")
    print(f"Корневая папка: {root}")

    results = {}
    rss_before = _peak_rss_mb()

    # 1. get_photos_subtree
    t0 = time.perf_counter()
    photos = catalog.get_photos_subtree(root)
    t_subtree = (time.perf_counter() - t0) * 1000
    results["get_photos_subtree"] = (t_subtree, len(photos))
    print(f"get_photos_subtree: {t_subtree:.1f} мс ({len(photos)} фото)")

    # 2. "открытие папки до первой страницы" (модель)
    thumbs = Path("/tmp/scratchpad/bench_thumbs")
    thumbs.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    m = PhotoListModel(str(thumbs))
    m.setPhotos(photos)
    _ = m.rowCount()
    t_open = (time.perf_counter() - t0) * 1000
    results["open_folder_first_page"] = (t_open, m.rowCount())
    print(f"открытие (первая страница): {t_open:.1f} мс (строк: {m.rowCount()})")

    # 3. search_photos x3
    queries = ["img", "2024", ".jpg"]
    search_times = []
    for q in queries:
        t0 = time.perf_counter()
        r = catalog.search_photos(q, limit=5000)
        dt = (time.perf_counter() - t0) * 1000
        search_times.append((q, dt, len(r)))
        print(f"search '{q}': {dt:.1f} мс ({len(r)} результатов)")
    results["search"] = search_times

    rss_after = _peak_rss_mb()
    results["rss_peak_mb"] = rss_after
    print(f"RAM (RSS): {rss_before:.1f} → {rss_after:.1f} МБ (пик {rss_after:.1f})")

    if args.out:
        lines = []
        lines.append(f"# Benchmark: {db.name}")
        lines.append(f"Корневая папка: {root} ({len(photos)} фото)")
        lines.append(f"get_photos_subtree: {t_subtree:.1f} мс")
        lines.append(f"открытие (первая страница): {t_open:.1f} мс")
        for q, dt, n in search_times:
            lines.append(f"search '{q}': {dt:.1f} мс ({n} результатов)")
        lines.append(f"RAM RSS: {rss_after:.1f} МБ")
        Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"Результаты записаны: {args.out}")


if __name__ == "__main__":
    main()