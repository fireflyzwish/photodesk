#!/usr/bin/env python3
"""Скачать минимальный набор файлов DINOv2-small int8 для сборки.

Используется локальной сборкой AppImage и GitHub Actions: модель не лежит
в репозитории, но нужна для работы нейро-поиска дубликатов.
"""

from __future__ import annotations

import sys
from pathlib import Path

from huggingface_hub import snapshot_download

REPO = "onnx-community/dinov2-small-ONNX"
TARGET = Path(".model-cache/candidates/dinov2-small-int8")
PATTERNS = ["onnx/model_int8.onnx", "preprocessor_config.json", "config.json"]


def main() -> int:
    TARGET.mkdir(parents=True, exist_ok=True)
    snapshot_download(repo_id=REPO, local_dir=str(TARGET), allow_patterns=PATTERNS)
    missing = [p for p in (TARGET / "onnx/model_int8.onnx", TARGET / "preprocessor_config.json")
               if not p.is_file()]
    if missing:
        print("Не скачаны:", ", ".join(str(p) for p in missing), file=sys.stderr)
        return 1
    print(f"Модель готова: {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
