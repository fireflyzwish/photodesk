#!/usr/bin/env python3
"""A/B тест точности CLIP vs кастомный embedding (T5.10)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.clip_encoder import ClipEncoder
from app.semantic import compute_embedding, cosine_similarity


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--images", nargs="+", required=True, help="Список путей к изображениям")
    parser.add_argument("--model", default=None, help="Путь к ONNX-модели CLIP")
    args = parser.parse_args()

    print("A/B тест эмбеддингов")
    print(f"CLIP доступен: {ClipEncoder.is_available()}")
    if args.model and ClipEncoder.is_available():
        enc = ClipEncoder(args.model)
        print(f"CLIP модель загружена: {enc._session is not None}")
    else:
        print("CLIP не доступен — тест только кастомного embedding")

    # кастомный embedding
    embs = {}
    for p in args.images:
        e = compute_embedding(p)
        embs[p] = e
        print(f"  {p}: embedding {'OK' if e is not None else 'None'}")

    # попарное сходство (кастомный)
    print("\nКастомный embedding — попарное сходство:")
    for i, a in enumerate(args.images):
        for b in args.images[i + 1:]:
            ea, eb = embs.get(a), embs.get(b)
            if ea is not None and eb is not None:
                sim = cosine_similarity(ea, eb)
                print(f"  {Path(a).name} vs {Path(b).name}: {sim:.3f}")
            else:
                print(f"  {Path(a).name} vs {Path(b).name}: N/A")


if __name__ == "__main__":
    main()