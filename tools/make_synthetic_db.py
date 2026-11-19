#!/usr/bin/env python3
"""Генерация синтетической БД PhotoDesk для замеров производительности.

Создаёт catalog.db + similarity.db ТЕКУЩЕЙ схемы (через Catalog, с миграциями)
в указанном месте. Файлов на диске не создаёт (только записи в БД), миниатюры
помечаются как отсутствующие (thumb=NULL).

Использование:
    python tools/make_synthetic_db.py --photos 100000 --folders 500 --out /tmp/synth.db --seed 42
"""

from __future__ import annotations

import argparse
import os
import random
import shutil
import sqlite3
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog

IMAGE_EXTS = [".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"]
VIDEO_EXTS = [".mp4", ".mov", ".mkv", ".avi"]
DOC_EXTS = [".pdf", ".txt", ".docx"]
ALL_EXTS = IMAGE_EXTS + VIDEO_EXTS + DOC_EXTS
TAGS = ["семья", "отпуск", "работа", "природа", "город", "портрет", "ночь", "лето", "зима", "животные"]


def _work_catalog_path() -> Path:
    base = os.environ.get("PHOTODESK_HOME")
    if not base:
        base = str(Path.home() / ".photodesk")
    return (Path(base) / "catalog.db").resolve()


def _is_work_path(out: Path) -> bool:
    out_r = out.resolve()
    if out_r == _work_catalog_path():
        return True
    # также запретим любую запись внутри рабочей папки данных
    work_dir = _work_catalog_path().parent
    try:
        out_r.relative_to(work_dir)
        return True
    except ValueError:
        return False


def _progress(done: int, total: int, label: str = ""):
    pct = (done / total * 100) if total else 100
    bar = "#" * int(pct / 2)
    print(f"\r{label}: {done}/{total} ({pct:5.1f}%) [{bar:<50}]", end="", flush=True)
    if done >= total:
        print()


def generate_folders(rng: random.Random, n: int) -> list[tuple[str, str | None, str]]:
    """Возвращает список (path, parent, name)."""
    roots = ["/synth/root1", "/synth/root2", "/synth/root3"]
    folders: list[tuple[str, str | None, str]] = []
    for r in roots:
        folders.append((r, None, r.split("/")[-1]))
    # генерируем вложенные
    current = list(roots)
    idx = 0
    while len(folders) < n:
        parent = rng.choice(current)
        depth = parent.count("/")
        if depth > 6:
            parent = rng.choice(roots)
        name = f"folder_{len(folders):05d}"
        path = f"{parent}/{name}"
        folders.append((path, parent, name))
        current.append(path)
        idx += 1
        if idx % 1000 == 0:
            _progress(len(folders), n, "folders")
    return folders[:n]


def main():
    parser = argparse.ArgumentParser(description="Generate synthetic PhotoDesk DB")
    parser.add_argument("--photos", type=int, required=True, choices=[100000, 1000000])
    parser.add_argument("--folders", type=int, default=1000)
    parser.add_argument("--out", type=str, required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    out = Path(args.out)
    if _is_work_path(out):
        print("ОШИБКА: --out совпадает с рабочим путём БД. Отказ.", file=sys.stderr)
        sys.exit(1)

    rng = random.Random(args.seed)
    np.random.seed(args.seed)

    # чистим старые файлы
    for suffix in ("", "-wal", "-shm", "_similarity.db", "_similarity.db-wal", "_similarity.db-shm"):
        p = Path(str(out) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
    sim_path = out.parent / "similarity" / (out.stem + "_similarity.db")
    # Catalog ожидает similarity рядом? Передадим явно
    sim_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(sim_path) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    out.parent.mkdir(parents=True, exist_ok=True)

    print(f"Создаю БД: {out}")
    catalog = Catalog(out, similarity_path=sim_path)

    # --- папки ---
    print("Генерация папок...")
    folders = generate_folders(rng, args.folders)
    _progress(len(folders), len(folders), "folders")

    conn = catalog._conn()
    try:
        conn.executemany(
            "INSERT OR IGNORE INTO folders(path,parent,name,photo_count) VALUES(?,?,?,0)",
            [(f[0], f[1], f[2]) for f in folders],
        )
        # roots: первые 3
        for r in [f[0] for f in folders[:3]]:
            conn.execute("INSERT OR IGNORE INTO roots(path,mode) VALUES(?, 'always')", (r,))
        # folder_scan
        conn.executemany(
            "INSERT OR REPLACE INTO folder_scan(path,dir_mtime) VALUES(?,?)",
            [(f[0], rng.randint(1_000_000_000, 2_000_000_000)) for f in folders],
        )
        conn.commit()
    finally:
        conn.close()

    folder_paths = [f[0] for f in folders]

    # --- фото ---
    total = args.photos
    chunk = 5000
    done = 0
    print("Генерация фото...")
    # счётчики по папкам
    counts = {fp: 0 for fp in folder_paths}

    def make_photo(i: int):
        fp = rng.choice(folder_paths)
        ext = rng.choice(ALL_EXTS)
        name = f"img_{i:07d}{ext}"
        path = f"{fp}/{name}"
        size = rng.randint(50_000, 15_000_000)
        mtime = rng.randint(1_500_000_000, 1_700_000_000)
        is_video = ext in VIDEO_EXTS
        width = rng.choice([1920, 3840, 1080, 2560, 4032]) if not is_video else rng.choice([1920, 1280])
        height = rng.choice([1080, 2160, 1920, 1440, 3024]) if not is_video else rng.choice([1080, 720])
        exif_dt = None
        if ext in IMAGE_EXTS and rng.random() < 0.7:
            exif_dt = f"{rng.randint(2018,2025)}:{rng.randint(1,12):02d}:{rng.randint(1,28):02d} {rng.randint(0,23):02d}:{rng.randint(0,59):02d}:{rng.randint(0,59):02d}"
        duration = rng.randint(5, 300) if is_video else 0
        counts[fp] += 1
        return (path, fp, name, size, mtime, width, height, exif_dt, None, duration)

    batch = []
    for i in range(total):
        batch.append(make_photo(i))
        if len(batch) >= chunk:
            conn = catalog._conn()
            try:
                conn.executemany(
                    "INSERT INTO photos(path,folder,name,size,mtime,width,height,exif_dt,thumb,duration) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    batch,
                )
                conn.commit()
            finally:
                conn.close()
            done += len(batch)
            batch.clear()
            _progress(done, total, "photos")
    if batch:
        conn = catalog._conn()
        try:
            conn.executemany(
                "INSERT INTO photos(path,folder,name,size,mtime,width,height,exif_dt,thumb,duration) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                batch,
            )
            conn.commit()
        finally:
            conn.close()
        done += len(batch)
        batch.clear()
        _progress(done, total, "photos")

    # обновить photo_count в folders
    conn = catalog._conn()
    try:
        for fp, c in counts.items():
            conn.execute("UPDATE folders SET photo_count=? WHERE path=?", (c, fp))
        conn.commit()
    finally:
        conn.close()

    # --- теги ---
    print("Генерация тегов...")
    all_paths = None
    conn = catalog._conn()
    try:
        rows = conn.execute("SELECT path FROM photos").fetchall()
        all_paths = [r[0] for r in rows]
    finally:
        conn.close()

    # tags
    conn = catalog._conn()
    try:
        conn.executemany("INSERT OR IGNORE INTO tags(name) VALUES(?)", [(t,) for t in TAGS])
        conn.commit()
    finally:
        conn.close()

    photo_tags_batch = []
    tagged = 0
    for pth in all_paths:
        if rng.random() < 0.3:
            ntags = rng.randint(1, 3)
            for t in rng.sample(TAGS, ntags):
                photo_tags_batch.append((pth, t))
            tagged += 1
        if len(photo_tags_batch) >= chunk:
            conn = catalog._conn()
            try:
                conn.executemany("INSERT OR IGNORE INTO photo_tags(path,tag) VALUES(?,?)", photo_tags_batch)
                conn.commit()
            finally:
                conn.close()
            photo_tags_batch.clear()
    if photo_tags_batch:
        conn = catalog._conn()
        try:
            conn.executemany("INSERT OR IGNORE INTO photo_tags(path,tag) VALUES(?,?)", photo_tags_batch)
            conn.commit()
        finally:
            conn.close()
        photo_tags_batch.clear()
    print(f"Помечено тегами: {tagged}")

    # --- FTS ---
    print("Заполнение FTS5...")
    catalog.populate_fts()
    print("FTS готово.")

    # --- similarity.db ---
    print("Генерация similarity.db (file_hashes, photo_semantic)...")
    # file_hashes для ~50%
    sample_hashes = rng.sample(all_paths, int(len(all_paths) * 0.5))
    fh_batch = []
    done = 0
    for pth in sample_hashes:
        # найдём size/mtime
        fh_batch.append((pth, rng.randint(50_000, 15_000_000), rng.randint(1_500_000_000, 1_700_000_000),
                        None, None))
        if len(fh_batch) >= chunk:
            conn = catalog._conn()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO sim.file_hashes(path,size,mtime,sha256,dhash) VALUES(?,?,?,?,?)",
                    fh_batch,
                )
                conn.commit()
            finally:
                conn.close()
            done += len(fh_batch)
            fh_batch.clear()
            _progress(done, len(sample_hashes), "file_hashes")
    if fh_batch:
        conn = catalog._conn()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO sim.file_hashes(path,size,mtime,sha256,dhash) VALUES(?,?,?,?,?)",
                fh_batch,
            )
            conn.commit()
        finally:
            conn.close()
        done += len(fh_batch)
        fh_batch.clear()
        _progress(done, len(sample_hashes), "file_hashes")

    # photo_semantic для ~20%
    sample_sem = rng.sample(all_paths, int(len(all_paths) * 0.2))
    ps_batch = []
    done = 0
    for pth in sample_sem:
        emb = np.random.rand(424).astype(np.float32)
        emb = emb / (np.linalg.norm(emb) + 1e-8)
        phash = "".join(rng.choice("0123456789abcdef") for _ in range(16))
        ps_batch.append((pth, phash, emb.tobytes(), float(rng.randint(1_500_000_000, 1_700_000_000)),
                        rng.randint(1_500_000_000, 1_700_000_000), 2))
        if len(ps_batch) >= 1000:
            conn = catalog._conn()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO sim.photo_semantic(path,phash,embedding,exif_dt,mtime,emb_ver) "
                    "VALUES(?,?,?,?,?,?)",
                    ps_batch,
                )
                conn.commit()
            finally:
                conn.close()
            done += len(ps_batch)
            ps_batch.clear()
            _progress(done, len(sample_sem), "photo_semantic")
    if ps_batch:
        conn = catalog._conn()
        try:
            conn.executemany(
                "INSERT OR REPLACE INTO sim.photo_semantic(path,phash,embedding,exif_dt,mtime,emb_ver) "
                "VALUES(?,?,?,?,?,?)",
                ps_batch,
            )
            conn.commit()
        finally:
            conn.close()
        done += len(ps_batch)
        ps_batch.clear()
        _progress(done, len(sample_sem), "photo_semantic")

    print(f"\nГотово. БД: {out}")
    print(f"Фото: {total}, папок: {len(folders)}, тегов: {len(TAGS)}")


if __name__ == "__main__":
    main()