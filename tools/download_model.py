#!/usr/bin/env python3
"""Скачать минимальный набор ONNX-моделей DINOv2/DINOv3 для сборки.

Используется локальной сборкой AppImage/Windows-EXE и GitHub Actions:
модели не лежат в репозитории, но нужны для работы нейро-поиска дубликатов.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from huggingface_hub import snapshot_download

MODELS: dict[str, dict] = {
    "dinov2": {
        "repo": "onnx-community/dinov2-small-ONNX",
        "target": Path(".model-cache/candidates/dinov2-small-int8"),
        "patterns": ["onnx/model_int8.onnx", "preprocessor_config.json", "config.json"],
        "required": [
            "onnx/model_int8.onnx",
            "preprocessor_config.json",
        ],
    },
    "dinov3": {
        "repo": "onnx-community/dinov3-vits16-pretrain-lvd1689m-ONNX",
        "target": Path(".model-cache/candidates/dinov3-vits16-int8"),
        "patterns": [
            "onnx/model_quantized.onnx",
            "onnx/model_quantized.onnx_data",
            "preprocessor_config.json",
            "config.json",
        ],
        "required": [
            "onnx/model_quantized.onnx",
            "onnx/model_quantized.onnx_data",
            "preprocessor_config.json",
        ],
    },
}

# Совместимость с прежними импортами/DOC: DINOv2 по умолчанию.
REPO = MODELS["dinov2"]["repo"]
TARGET = MODELS["dinov2"]["target"]
PATTERNS = MODELS["dinov2"]["patterns"]


def download(name: str) -> bool:
    spec = MODELS[name]
    target: Path = spec["target"]
    target.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        repo_id=spec["repo"],
        local_dir=str(target),
        allow_patterns=spec["patterns"],
    )
    missing = [rel for rel in spec["required"] if not (target / rel).is_file()]
    if missing:
        print(
            f"{name}: Не скачаны: " + ", ".join(str(target / rel) for rel in missing),
            file=sys.stderr,
        )
        return False
    print(f"Модель {name} готова: {target}")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--model",
        choices=("all", *MODELS),
        default="all",
        help="какие модели скачать (по умолчанию обе: DINOv2 и DINOv3)",
    )
    args = ap.parse_args()
    names = list(MODELS) if args.model == "all" else [args.model]
    ok = True
    for name in names:
        ok = download(name) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
