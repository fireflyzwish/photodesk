#!/usr/bin/env python3
"""Генерация реальных файлов миниатюр для синтетической БД (для замеров RAM)."""

from __future__ import annotations

import argparse
import os
import random
import sys
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog import Catalog


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--count", type=int, default=5000)
    parser.add_argument("--thumbs-dir", required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    db = Path(args.db)
    thumbs_dir = Path(args.thumbs_dir)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    sim = db.parent / "similarity" / (db.stem + "_similarity.db")
    catalog = Catalog(db, similarity_path=sim)

    conn = catalog._conn()
    try:
        rows = conn.execute("SELECT path, size, mtime FROM photos LIMIT ?", (args.count,)).fetchall()
    finally:
        conn.close()

    print(f"Генерация {len(rows)} миниатюр в {thumbs_dir}")
    updated = 0
    for i, r in enumerate(rows):
        path = r["path"]
        thumb_name = f"thumb_{i:06d}.jpg"
        thumb_path = str(thumbs_dir / thumb_name)
        # создаём маленькую картинку
        img = Image.new("RGB", (rng.randint(64, 256), rng.randint(64, 256)),
                        (rng.randint(0, 255), rng.randint(0, 255), rng.randint(0, 255)))
        img.save(thumb_path, "JPEG", quality=80)
        # обновляем БД
        c = catalog._conn()
        try:
            c.execute("UPDATE photos SET thumb=? WHERE path=?", (thumb_path, path))
            c.commit()
        finally:
            c.close()
        updated += 1
        if (i + 1) % 500 == 0:
            print(f"  {i+1}/{len(rows)}")
    print(f"Готово: {updated} миниатюр")


if __name__ == "__main__":
    main()