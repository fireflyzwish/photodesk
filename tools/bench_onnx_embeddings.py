#!/usr/bin/env python3
"""Сравнение лёгких ONNX vision-энкодеров на реальной коллекции PhotoDesk.

Модели: DINOv2-small int8 (384), DINOv3 ViT-S/16 quantized (384),
MobileCLIP S0 vision int8 (512), CLIP ViT-B/32 int8 (512). Метрики: размер,
RAM, скорость CPU, качество по известным парам дубликатов и случайным негативам.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import resource
import sqlite3
import time
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageOps

logger = logging.getLogger("bench")

MODELS = {
    "dinov2-small-int8": ("model_int8.onnx", "last_hidden_state"),
    "dinov3-vits16-int8": ("model_quantized.onnx", "last_hidden_state"),
    "mobileclip-s0-int8": ("vision_model_int8.onnx", "image_embeds"),
    "clip-b32-int8": ("model_int8.onnx", "image_embeds"),
}


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def preprocess(path: Path, cfg: dict) -> np.ndarray:
    with Image.open(path) as opened:
        img = ImageOps.exif_transpose(opened).convert("RGB")
    short = int(cfg["size"]["shortest_edge"])
    w, h = img.size
    scale = short / min(w, h)
    img = img.resize((max(short, round(w * scale)), max(short, round(h * scale))),
                     Image.Resampling.BICUBIC if cfg.get("resample", 3) >= 3 else Image.Resampling.BILINEAR)
    w, h = img.size
    left = (w - cfg["crop_size"]["width"]) // 2
    top = (h - cfg["crop_size"]["height"]) // 2
    img = img.crop((left, top, left + cfg["crop_size"]["width"], top + cfg["crop_size"]["height"]))
    arr = np.asarray(img, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    if cfg.get("do_normalize"):
        arr = (arr - np.array(cfg["image_mean"], dtype=np.float32)[None, :, None, None])
        arr = arr / np.array(cfg["image_std"], dtype=np.float32)[None, :, None, None]
    return np.ascontiguousarray(arr)


def load_session(name: str, threads: int = 4):
    root = Path(os.environ.get(
        "PHOTODESK_BENCH_MODELS",
        str(Path(__file__).resolve().parent.parent / ".model-cache" / "candidates"),
    )) / name
    filename, output = MODELS[name]
    cfg = json.loads((root / "preprocessor_config.json").read_text())
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(root / "onnx" / filename), sess_options=opts,
                                   providers=[("CPUExecutionProvider", {})])
    return session, cfg, output


def embed(session, cfg, output, path: Path) -> np.ndarray:
    feed = {"pixel_values": preprocess(path, cfg)}
    # У CLIP в графе есть текстовые входы — эмбеддинг изображения от них
    # не зависит, подаём минимальный валидный baseline.
    for inp in session.get_inputs():
        if inp.name == "input_ids":
            feed["input_ids"] = np.zeros((1, 77), dtype=np.int64)
        elif inp.name == "attention_mask":
            feed["attention_mask"] = np.ones((1, 77), dtype=np.int64)
    out = session.run([output], feed)[0]
    if out.ndim == 3:  # DINOv2: (B, tokens, dim) -> CLS token
        out = out[:, 0, :]
    vector = out.reshape(-1).astype(np.float32)
    vector /= max(1e-9, float(np.linalg.norm(vector)))
    return vector


def collect_synthetic_pairs(db: Path, limit: int = 200, path_prefix: str | None = None):
    """Позитив — то же фото с кадрированием/ресайзом; негатив — случайные фото.

    ``path_prefix`` ограничивает выборку одним каталогом; без него берутся
    любые доступные файлы из каталога.
    """
    cat = sqlite3.connect(db / "catalog.db")
    if path_prefix:
        prefix = str(path_prefix).rstrip("/\\") + "/%"
        all_paths = [r[0] for r in cat.execute(
            "SELECT path FROM photos WHERE path LIKE ? LIMIT 200000", (prefix,)
        )]
    else:
        all_paths = [r[0] for r in cat.execute(
            "SELECT path FROM photos LIMIT 200000"
        )]
    cat.close()
    if len(all_paths) < 100:  # чистая БД после сброса — фото прямо с диска
        root = Path.home() / "Изображения"
        all_paths = [str(p) for p in root.rglob("*")
                     if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")][:20000]
    rng = np.random.default_rng(7)
    candidates = []
    for _ in range(limit * 30):  # ~30% файлов доступно, остальные на отключённом диске
        p = all_paths[int(rng.integers(len(all_paths)))]
        if Path(p).is_file():
            candidates.append(p)
        if len(candidates) >= limit:
            break
    base = Path.home() / ".photodesk" / "bench_aug"
    base.mkdir(parents=True, exist_ok=True)
    positives: list[tuple[str, str]] = []
    for i, p in enumerate(candidates):
        try:
            with Image.open(p) as im:
                img = ImageOps.exif_transpose(im).convert("RGB")
            w, h = img.size
            # жёстче, чем простой resize: случайный кроп 60–90%, сдвиг,
            # JPEG-перекодирование — «тот же кадр, другой ракурс/качество»
            scale = float(rng.uniform(0.60, 0.90))
            cw, ch = int(w * scale), int(h * scale)
            left = int(rng.uniform(0, max(1, w - cw)))
            top = int(rng.uniform(0, max(1, h - ch)))
            crop = img.crop((left, top, left + cw, top + ch))
            crop.thumbnail((max(256, w // 2), max(256, h // 2)), Image.Resampling.BILINEAR)
            out = base / f"aug_{i:05d}.jpg"
            crop.save(out, quality=int(rng.integers(70, 95)))
            positives.append((p, str(out)))
        except Exception:
            continue
    negatives = []
    for _ in range(len(positives)):
        a, b = rng.choice(len(candidates), size=2, replace=False)
        negatives.append((candidates[int(a)], candidates[int(b)]))
    return positives, negatives


def collect_pairs(db: Path, limit: int = 600):
    sim = sqlite3.connect(db / "similarity" / "similarity.db")
    cat = sqlite3.connect(db / "catalog.db")
    positives: list[tuple[str, str]] = []
    rows = sim.execute(
        "SELECT group_id, path FROM duplicate_cache_groups WHERE kind IN ('exact','similar') "
        "AND group_id < 200 ORDER BY group_id, rowid"
    ).fetchall()
    groups: dict[int, list[str]] = {}
    for gid, path in rows:
        groups.setdefault(gid, []).append(path)
    for paths in groups.values():
        for i in range(len(paths) - 1):
            positives.append((paths[i], paths[i + 1]))
            if len(positives) >= limit // 2:
                break
        if len(positives) >= limit // 2:
            break
    all_paths = [r[0] for r in cat.execute("SELECT path FROM photos LIMIT 200000")]
    rng = np.random.default_rng(42)
    negatives = []
    for _ in range(limit // 2):
        a, b = rng.choice(len(all_paths), size=2, replace=False)
        negatives.append((all_paths[int(a)], all_paths[int(b)]))
    sim.close()
    cat.close()
    return positives, negatives


def auc(pos_scores: np.ndarray, neg_scores: np.ndarray) -> float:
    # Mann–Whitney U, без scipy
    greater = (pos_scores[:, None] > neg_scores[None, :]).sum()
    equal = (pos_scores[:, None] == neg_scores[None, :]).sum()
    return float((greater + 0.5 * equal) / (len(pos_scores) * len(neg_scores)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(Path.home() / ".photodesk"))
    ap.add_argument("--pairs", type=int, default=300)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--path-prefix", default=None,
                    help="ограничить выборку фото одним каталогом (например, /home/user/Photos)")
    args = ap.parse_args()
    if args.synthetic:
        pairs_pos, pairs_neg = collect_synthetic_pairs(
            Path(args.db), args.pairs, args.path_prefix
        )
    else:
        pairs_pos, pairs_neg = collect_pairs(Path(args.db), args.pairs * 2)
    paths = []
    for a, b in pairs_pos + pairs_neg:
        paths.extend([a, b])
    paths = list(dict.fromkeys(paths))
    print(f"images={len(paths)} positives={len(pairs_pos)} negatives={len(pairs_neg)}", flush=True)
    index = {p: i for i, p in enumerate(paths)}

    for name in MODELS:
        session, cfg, output = load_session(name, args.threads)
        t0 = time.monotonic()
        good: list[int] = []
        vecs: list[np.ndarray] = []
        for i, p in enumerate(paths):
            if not Path(p).is_file():
                vecs.append(np.zeros(1, dtype=np.float32))
                continue
            try:
                vecs.append(embed(session, cfg, output, Path(p)))
                good.append(i)
            except Exception:
                vecs.append(np.zeros(1, dtype=np.float32))
        elapsed = time.monotonic() - t0
        dim = len(vecs[good[0]])
        matrix = np.stack([v if v.size == dim else np.zeros(dim, dtype=np.float32) for v in vecs])
        ps = np.array([float(matrix[index[a]] @ matrix[index[b]]) for a, b in pairs_pos
                       if a in index and b in index])
        ns = np.array([float(matrix[index[a]] @ matrix[index[b]]) for a, b in pairs_neg
                       if a in index and b in index])
        # recall@1/@5: для каждой аугментации оригинал должен быть в топ-K
        ranks = []
        for aug, original in pairs_pos:
            if aug not in index or original not in index:
                continue
            scores = matrix @ matrix[index[aug]]
            scores[index[aug]] = -2.0
            order = np.argsort(-scores)
            rank = int(np.where(order == index[original])[0][0]) + 1
            ranks.append(rank)
        r1 = sum(r <= 1 for r in ranks) / max(1, len(ranks))
        r5 = sum(r <= 5 for r in ranks) / max(1, len(ranks))
        print(f"{name}: dim={dim} time={elapsed:.1f}s ({len(good)/elapsed:.2f} img/s) "
              f"AUC={auc(ps, ns):.3f} pos_mean={ps.mean():.3f} neg_mean={ns.mean():.3f} "
              f"R@1={r1:.2f} R@5={r5:.2f} RSS={rss_mb():.0f}MB", flush=True)


if __name__ == "__main__":
    main()
