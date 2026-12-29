"""DINOv2-small ONNX — лёгкий энкодер для поиска похожих фото.

Модель: onnx-community/dinov2-small-ONNX (int8, 24 МБ), выход CLS-токен
384 float, L2-нормализован. Зависимости (onnxruntime) импортируются лениво:
при отсутствии модели/рантайма фича отключается, приложение не падает.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
from pathlib import Path

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

SPACE = "dinov2_small"
DIM = 384
MODEL_ID = "onnx-community/dinov2-small-ONNX"
def _bundled_model_dir() -> Path:
    """Каталог модели внутри PyInstaller-бандла (_MEIPASS/_internal)."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / ".model-cache" / "candidates" / "dinov2-small-int8"
    return (
        Path(__file__).resolve().parent.parent
        / ".model-cache" / "candidates" / "dinov2-small-int8"
    )


DEFAULT_MODEL_DIR = _bundled_model_dir()
ONNX_FILE = Path("onnx") / "model_int8.onnx"
# этот файл уже проиндексирован под таким версионным хешем в БД.
# При копировании модели в AppImage меняется mtime, и старый расчёт версии
# давал бы новую версию → полная переиндексация 864 тыс. фото.
KNOWN_WEIGHTS_SHA1 = "d050e6e9c15a043a8132965047226cbc67bd04c9"
KNOWN_VERSION = "27f188b1e0b3"

_lock = threading.RLock()
_session = None
_config: dict | None = None
_loaded_dir: str | None = None
_loaded_version: str | None = None
_version_cache: str | None = None
# stat-ключ (путь, размер, mtime_ns) последних расчётов model_version:
# пока файл весов не менялся, не хешируем 24 МБ заново на каждом вызове.
_version_stat: tuple | None = None


class OnnxEmbeddingUnavailable(RuntimeError):
    """Модель/рантайм недоступны — поиск по этому пространству отключается."""


def model_dir() -> Path:
    override = os.environ.get("PHOTODESK_DINO_DIR")
    return Path(override).expanduser() if override else DEFAULT_MODEL_DIR


def model_files(root: Path | None = None):
    base = root or model_dir()
    return base / ONNX_FILE, base / "preprocessor_config.json"


def is_available(root: Path | None = None) -> bool:
    weights, config = model_files(root)
    return weights.is_file() and config.is_file()


def is_readable(root: Path | None = None) -> bool:
    """Модель не только присутствует, но и читаема (не пустая, R_OK).

    is_available проверяет только наличие файлов; битый/недоступный ONNX
    иначе всплывает уже в фоновом потоке. Дешёвая проверка — без загрузки
    сессии, чтобы не блокировать UI-поток в start()."""
    weights, config = model_files(root)
    try:
        return (
            weights.is_file() and config.is_file()
            and weights.stat().st_size > 0
            and os.access(weights, os.R_OK) and os.access(config, os.R_OK)
        )
    except OSError:
        return False


def model_version(root: Path | None = None) -> str:
    """Версия весов: sha1 от config.json + st_size/st_mtime файла весов.

    12 hex-символов. Меняется, если модель заменить на другую — кэш
    эмбеддингов перестанет совпадать и индекс пересчитается сам.
    Кэшируется по stat(путь, размер, mtime_ns): пока файл не менялся,
    не хешируем 24 МБ заново на каждом вызове (раньше — на каждом поиске).
    """
    global _version_cache, _version_stat
    weights, config = model_files(root)
    try:
        stat = weights.stat()
        stat_key = (str(weights), stat.st_size, stat.st_mtime_ns)
        if _version_cache is not None and _version_stat == stat_key:
            return _version_cache
        digest = hashlib.sha1()
        digest.update(config.read_bytes())
        digest.update(f"{stat.st_size}|{int(stat.st_mtime)}".encode())
        value = digest.hexdigest()[:12]
        if value != KNOWN_VERSION:
            # mtime у скопированной модели другой — сверяем содержимое весов,
            # чтобы бандл не выглядел как новая версия и не переиндексировал всё
            with weights.open("rb") as fh:
                weights_sha1 = hashlib.file_digest(fh, "sha1").hexdigest()
            if weights_sha1 == KNOWN_WEIGHTS_SHA1:
                value = KNOWN_VERSION
        _version_cache, _version_stat = value, stat_key
        return value
    except OSError:
        return "unknown"


def init_session(root: Path | None = None, threads: int = 4):
    """Загрузить сессию. Кэш действующ только пока версия весов не изменилась:
    иначе замена весов на месте при запущенном приложении отлаживала бы старую
    сессию под новым model_version и травила кэш эмбеддингов."""
    global _session, _config, _loaded_dir, _loaded_version
    base = str(root or model_dir())
    with _lock:
        if _session is not None and _loaded_dir == base:
            if _loaded_version == model_version(root):
                return _session
            # версия весов сменилась — сбрасываем старую сессию, грузим новую
            _session = _config = _loaded_dir = _loaded_version = None
        if not is_available(root):
            raise OnnxEmbeddingUnavailable(f"модель DINOv2 не найдена: {base}")
        try:
            import json

            import onnxruntime as ort

            weights, config_path = model_files(root)
            options = ort.SessionOptions()
            options.intra_op_num_threads = max(1, min(8, threads))
            options.inter_op_num_threads = 1
            session = ort.InferenceSession(
                str(weights), sess_options=options, providers=[("CPUExecutionProvider", {})]
            )
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise OnnxEmbeddingUnavailable(f"не удалось загрузить DINOv2 ONNX: {exc}") from exc
        _session, _config, _loaded_dir = session, config, base
        _loaded_version = model_version(root)
        logger.info("DINOv2-small ONNX загружен: %s (версия %s)", base, _loaded_version)
        return session


def preprocess(image: Image.Image, cfg: dict):
    import numpy as np

    short = int(cfg["size"]["shortest_edge"])
    w, h = image.size
    scale = short / min(w, h)
    image = image.resize(
        (max(short, round(w * scale)), max(short, round(h * scale))),
        Image.Resampling.BICUBIC if cfg.get("resample", 3) >= 3 else Image.Resampling.BILINEAR,
    )
    w, h = image.size
    cw, ch = cfg["crop_size"]["width"], cfg["crop_size"]["height"]
    left, top = (w - cw) // 2, (h - ch) // 2
    image = image.crop((left, top, left + cw, top + ch))
    arr = np.asarray(image, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    if cfg.get("do_normalize"):
        mean = np.array(cfg["image_mean"], dtype=np.float32)[None, :, None, None]
        std = np.array(cfg["image_std"], dtype=np.float32)[None, :, None, None]
        arr = (arr - mean) / std
    return np.ascontiguousarray(arr)


def encode_images(images: list[Image.Image], root: Path | None = None, threads: int = 4):
    import numpy as np

    if not images:
        return []
    with _lock:
        session = init_session(root, threads)
        cfg = _config
        assert cfg is not None
        batch = np.concatenate([preprocess(im, cfg) for im in images], axis=0)
        try:
            output = session.run(["last_hidden_state"], {"pixel_values": batch})[0]
        except Exception as exc:
            raise OnnxEmbeddingUnavailable(f"инференс DINOv2 не удался: {exc}") from exc
    vectors = output[:, 0, :].astype(np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-9)


def encode_file(path: str | Path, root: Path | None = None, threads: int = 4):
    source = Path(path)
    try:
        with Image.open(source) as opened:
            img = ImageOps.exif_transpose(opened).convert("RGB")
        return encode_images([img], root, threads)[0]
    except OnnxEmbeddingUnavailable:
        raise
    except Exception as exc:
        raise OnnxEmbeddingUnavailable(f"не удалось прочитать {source}: {exc}") from exc


def unload() -> None:
    global _session, _config, _loaded_dir, _loaded_version
    with _lock:
        _session, _config, _loaded_dir, _loaded_version = None, None, None, None
