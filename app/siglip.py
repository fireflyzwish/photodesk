"""SigLIP 2 (explicit-content) — классификация контента + эмбеддинги vision-блока.

Модель: prithivMLmods/siglip2-x256-explicit-content (fine-tune
google/siglip2-base-patch16-256, 5 классов, vision hidden=768).

Модуль намеренно не импортирует torch/transformers на этапе импорта приложения:
при отсутствии зависимостей или битых весов фича просто недоступна, а не
роняет весь PhotoDesk. Все обращения к модели идут под одним RLock —_shared
модель потокобезопасна только так.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

MODEL_REPO = "prithivMLmods/siglip2-x256-explicit-content"
DEFAULT_MODEL_DIR = Path.home() / ".photodesk" / "models" / "siglip2-x256-explicit-content"
EMBEDDING_DIM = 768
SPACE = "siglip2_explicit"
DEFAULT_MODEL_VERSION = "v1"

_lock = threading.RLock()
_loaded_dir: str | None = None
_processor: Any = None
_model: Any = None
_labels: dict[int, str] = {}
_version: str = DEFAULT_MODEL_VERSION


class SiglipUnavailable(RuntimeError):
    """Модель/зависимости недоступны — фича отключается без падения приложения."""


@dataclass
class SiglipResult:
    embedding: Any            # np.ndarray float32, L2-нормализован, dim=768
    probs: dict[str, float]   # {"Normal": 0.93, ...}
    label: str                # наиболее вероятный класс
    confidence: float


def model_dir() -> Path:
    """Каталог модели: настройка PHOTODESK_SIGLIP_MODEL или значение по умолчанию."""
    override = os.environ.get("PHOTODESK_SIGLIP_MODEL")
    return Path(override).expanduser() if override else DEFAULT_MODEL_DIR


def model_files(path: Path | None = None) -> tuple[Path, Path]:
    root = path or model_dir()
    return root / "config.json", root / "model.safetensors"


def model_version(path: Path | None = None) -> str:
    """Версия = хэш конфига + размер/mtime весов (быстро, без чтения 372 МБ)."""
    cfg, weights = model_files(path)
    try:
        digest = hashlib.sha1()
        digest.update(cfg.read_bytes())
        stat = weights.stat()
        digest.update(f"{stat.st_size}|{int(stat.st_mtime)}".encode())
        return digest.hexdigest()[:12]
    except OSError:
        return DEFAULT_MODEL_VERSION


def is_available(path: Path | None = None) -> bool:
    cfg, weights = model_files(path)
    return cfg.is_file() and weights.is_file()


def _load(path: Path | None = None) -> None:
    global _loaded_dir, _processor, _model, _labels, _version
    root = str(path or model_dir())
    if _model is not None and _loaded_dir == root:
        return
    if not is_available(path):
        raise SiglipUnavailable(f"модель SigLIP 2 не найдена: {root}")
    try:
        import torch
        from transformers import AutoImageProcessor, SiglipForImageClassification
    except Exception as exc:
        raise SiglipUnavailable(f"нет зависимостей torch/transformers: {exc}") from exc

    try:
        n_threads = max(1, min(8, int(os.environ.get("PHOTODESK_SIGLIP_THREADS", "4"))))
        torch.set_num_threads(n_threads)
        processor = AutoImageProcessor.from_pretrained(root, local_files_only=True)
        model = SiglipForImageClassification.from_pretrained(root, local_files_only=True)
        model.eval()
        cfg = model.config
        labels = {int(k): str(v) for k, v in (getattr(cfg, "id2label", None) or {}).items()}
        if not labels:
            raise SiglipUnavailable("в config.json нет id2label")
    except Exception as exc:
        raise SiglipUnavailable(f"не удалось загрузить SigLIP 2: {exc}") from exc

    with _lock:
        _processor, _model, _labels = processor, model, labels
        _loaded_dir, _version = root, model_version(path)
        logger.info("SigLIP 2 загружен: %s (версия %s, %d классов)", root, _version, len(_labels))


def encode_images(images: list[Image.Image], path: Path | None = None) -> list[SiglipResult]:
    """Батчевый инференс: L2-эмбеддинг + вероятности 5 классов."""
    if not images:
        return []
    with _lock:
        # сначала проверяем модель: при её отсутствии зависимые библиотеки
        # вообще не должны импортироваться (graceful degradation)
        _load(path)
        try:
            import numpy as np
            import torch

            inputs = _processor(images=images, return_tensors="pt")
            with torch.inference_mode():
                outputs = _model(**inputs)
                vision = _model.vision_model(pixel_values=inputs["pixel_values"])
                vectors = vision.pooler_output.detach().cpu().numpy().astype(np.float32)
                probs_tensor = torch.nn.functional.softmax(outputs.logits.detach().cpu(), dim=-1)
                probs_matrix = probs_tensor.numpy().astype(np.float32)
        except Exception as exc:
            raise SiglipUnavailable(f"инференс SigLIP 2 не удался: {exc}") from exc

    results: list[SiglipResult] = []
    for vector, probs in zip(vectors, probs_matrix, strict=False):
        norm = float(np.linalg.norm(vector))
        if norm > 0:
            vector = vector / norm
        scores = {
            _labels.get(i, f"class_{i}"): float(p)
            for i, p in enumerate(probs)
        }
        label = max(scores, key=lambda name: scores[name])
        results.append(SiglipResult(vector, scores, label, scores[label]))
    return results


def encode_file(path: str | Path, max_side: int = 1024) -> SiglipResult:
    """Безопасное чтение файла: EXIF-ориентация, RGB, уменьшение перед инференсом."""
    source = Path(path)
    try:
        with Image.open(source) as opened:
            oriented = ImageOps.exif_transpose(opened).convert("RGB")
            if max(oriented.size) > max_side:
                oriented.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
            return encode_images([oriented.copy()])[0]
    except SiglipUnavailable:
        raise
    except Exception as exc:
        raise SiglipUnavailable(f"не удалось прочитать {source}: {exc}") from exc


def unload() -> None:
    """Освободить веса (для смены модели/выхода)."""
    global _loaded_dir, _processor, _model, _labels
    with _lock:
        _model = None
        _processor = None
        _labels = {}
        _loaded_dir = None
