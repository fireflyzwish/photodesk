"""ONNX-энкодеры DINOv2/DINOv3 для поиска похожих фото.

Поддерживаются:
- DINOv2-small ONNX (int8, 384 признака, CLS-токен);
- DINOv3 ViT-S/16 ONNX (quantized, 384 признака, CLS-токен).

Модели хранятся отдельно (``.model-cache/candidates/<folder>``), а признаки —
в разных пространствах ``photo_embeddings.space``. Зависимости (onnxruntime)
импортируются лениво: при отсутствии модели/рантайма фича отключается,
приложение не падает.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelSpec:
    """Описание одной ONNX-модели и её пространства эмбеддингов."""

    space: str
    dim: int
    model_id: str
    display_name: str
    folder_name: str
    env_var: str
    weight_relpaths: tuple[str, ...]
    output_name: str = "last_hidden_state"
    known_weights_sha1: str | None = None
    known_version: str | None = None
    known_hash_kind: str = "weights"  # "weights" или "data"


DINOV2 = ModelSpec(
    space="dinov2_small",
    dim=384,
    model_id="onnx-community/dinov2-small-ONNX",
    display_name="DINOv2-small",
    folder_name="dinov2-small-int8",
    env_var="PHOTODESK_DINO_DIR",
    weight_relpaths=("onnx/model_int8.onnx",),
    known_weights_sha1="d050e6e9c15a043a8132965047226cbc67bd04c9",
    known_version="27f188b1e0b3",
)

DINOV3 = ModelSpec(
    space="dinov3_small",
    dim=384,
    model_id="onnx-community/dinov3-vits16-pretrain-lvd1689m-ONNX",
    display_name="DINOv3-small",
    folder_name="dinov3-vits16-int8",
    env_var="PHOTODESK_DINOV3_DIR",
    # onnx-community отдаёт quantized-модель с внешним .onnx_data;
    # остальные имена поддержаны для локальных/альтернативных конверсий.
    weight_relpaths=(
        "onnx/model_quantized.onnx",
        "onnx/model_int8.onnx",
        "onnx/model.onnx",
        "onnx/model_q4.onnx",
    ),
    # SHA1 файла model_quantized.onnx_data (стабильная версия при копировании
    # модели с другим mtime, как у DINOv2).
    known_weights_sha1="7fb3dc7c11bfdfa1c2899cb4bf7b724482a98602",
    known_version="7fb3dc7c11bf",
    known_hash_kind="data",
)

DEFAULT_SPEC = DINOV2
MODEL_SPECS: dict[str, ModelSpec] = {
    DINOV2.space: DINOV2,
    DINOV3.space: DINOV3,
}
SPACES = tuple(MODEL_SPECS)
SPACE_ALIASES = {
    "dinov2": DINOV2.space,
    "dinov2-small": DINOV2.space,
    "dinov2_small": DINOV2.space,
    "dinov3": DINOV3.space,
    "dinov3-small": DINOV3.space,
    "dinov3_small": DINOV3.space,
    "dinov3_vits16": DINOV3.space,
    "dinov3-vits16": DINOV3.space,
    "dinov3-vits16-int8": DINOV3.space,
}

# Совместимость со старым API: константы по умолчанию указывают на DINOv2.
SPACE = DINOV2.space
DIM = DINOV2.dim
MODEL_ID = DINOV2.model_id
DINOV2_SPACE = DINOV2.space
DINOV2_DIM = DINOV2.dim
DINOV2_MODEL_ID = DINOV2.model_id
DINOV3_SPACE = DINOV3.space
DINOV3_DIM = DINOV3.dim
DINOV3_MODEL_ID = DINOV3.model_id


def _bundled_model_dir(spec: ModelSpec = DEFAULT_SPEC) -> Path:
    """Каталог модели внутри PyInstaller-бандла (_MEIPASS/_internal)."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / ".model-cache" / "candidates" / spec.folder_name
    return (
        Path(__file__).resolve().parent.parent
        / ".model-cache" / "candidates" / spec.folder_name
    )


DEFAULT_MODEL_DIR = _bundled_model_dir(DINOV2)
ONNX_FILE = Path(DINOV2.weight_relpaths[0])
# этот файл уже проиндексирован под таким версионным хешем в БД.
# При копировании модели в AppImage меняется mtime, и старый расчёт версии
# давал бы новую версию → полная переиндексация 864 тыс. фото.
KNOWN_WEIGHTS_SHA1 = DINOV2.known_weights_sha1
KNOWN_VERSION = DINOV2.known_version

_lock = threading.RLock()
# (space, base_dir) -> (session, preprocessor_config, version)
_sessions: dict[tuple[str, str], tuple[object, dict, str]] = {}
# (space, weights_path, config_path) -> ((stat_key), version)
_version_cache: dict[tuple, tuple[tuple, str]] = {}
# Совместимость с прежними глобальными ссылками (DINOv2).
_session = None
_config: dict | None = None
_loaded_dir: str | None = None
_loaded_version: str | None = None
_version_stat: tuple | None = None


class OnnxEmbeddingUnavailable(RuntimeError):
    """Модель/рантайм недоступны — поиск по этому пространству отключается."""


def get_spec(space=None) -> ModelSpec:
    """Вернуть спецификацию модели по имени пространства/алиасу."""
    if space is None:
        return DEFAULT_SPEC
    if isinstance(space, ModelSpec):
        return space
    key = str(space).strip().lower()
    key = SPACE_ALIASES.get(key, key)
    spec = MODEL_SPECS.get(key)
    if spec is None:
        raise ValueError(f"неизвестное пространство эмбеддингов: {space!r}")
    return spec


def resolve_spec(space=None, default: ModelSpec | None = DEFAULT_SPEC) -> ModelSpec | None:
    """Как ``get_spec``, но для неизвестного значения возвращает ``default``."""
    try:
        return get_spec(space)
    except (TypeError, ValueError):
        return default


def is_known_space(space) -> bool:
    return resolve_spec(space, None) is not None


def normalize_space(space, default: str = DEFAULT_SPEC.space) -> str:
    spec = resolve_spec(space, None)
    return spec.space if spec is not None else default


def model_dir(spec=None) -> Path:
    spec = get_spec(spec)
    override = os.environ.get(spec.env_var)
    if override:
        return Path(override).expanduser()
    # Дополнительный общий override для DINO-моделей (удобно для тестов/сборок).
    if spec is DEFAULT_SPEC:
        legacy = os.environ.get("PHOTODESK_DINO_DIR")
        if legacy:
            return Path(legacy).expanduser()
    return _bundled_model_dir(spec)


def model_files(root: Path | None = None, spec=None):
    """Вернуть (путь_к_весам, путь_к_preprocessor_config).

    Для DINOv2 это ровно ``onnx/model_int8.onnx``. Для DINOv3 выбирается
    первый существующий файл из поддерживаемых имён (quantized/int8/onnx/q4).
    """
    spec = get_spec(spec)
    base = Path(root) if root is not None else model_dir(spec)
    weights: Path | None = None
    for rel in spec.weight_relpaths:
        candidate = base / rel
        if candidate.is_file():
            weights = candidate
            break
    if weights is None:
        weights = base / spec.weight_relpaths[0]
    return weights, base / "preprocessor_config.json"


def _companion_data_files(weights: Path) -> list[Path]:
    """Внешние данные ONNX (``model.onnx_data`` / ``model.onnx.data``)."""
    candidates = (
        Path(str(weights) + "_data"),
        Path(str(weights) + ".data"),
    )
    return [p for p in candidates if p.is_file()]


def is_available(root: Path | None = None, spec=None) -> bool:
    spec = resolve_spec(spec, None)
    if spec is None:
        return False
    weights, config = model_files(root, spec)
    return weights.is_file() and config.is_file()


def is_readable(root: Path | None = None, spec=None) -> bool:
    """Модель не только присутствует, но и читаема (не пустая, R_OK).

    is_available проверяет только наличие файлов; битый/недоступный ONNX
    иначе всплывает уже в фоновом потоке. Дешёвая проверка — без загрузки
    сессии, чтобы не блокировать UI-поток в start()."""
    spec = resolve_spec(spec, None)
    if spec is None:
        return False
    weights, config = model_files(root, spec)
    try:
        return (
            weights.is_file() and config.is_file()
            and weights.stat().st_size > 0
            and os.access(weights, os.R_OK) and os.access(config, os.R_OK)
        )
    except OSError:
        return False


def model_version(root: Path | None = None, spec=None) -> str:
    """Версия весов: sha1 от config.json + размер/mtime файла весов.

    12 hex-символов. Меняется, если модель заменить на другую — кэш
    эмбеддингов перестанет совпадать и индекс пересчитается сам.
    Кэшируется по stat(путь, размер, mtime_ns): пока файл не менялся,
    не хешируем десятки МБ заново на каждом вызове.
    """
    spec = get_spec(spec)
    weights, config = model_files(root, spec)
    try:
        stat = weights.stat()
        data_files = _companion_data_files(weights)
        data_stats = tuple(
            (p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in data_files
        )
        cache_key = (spec.space, str(weights), str(config))
        stat_key = (stat.st_size, stat.st_mtime_ns, data_stats)
        with _lock:
            cached = _version_cache.get(cache_key)
            if cached is not None and cached[0] == stat_key:
                return cached[1]
        digest = hashlib.sha1()
        digest.update(config.read_bytes())
        digest.update(f"{stat.st_size}|{int(stat.st_mtime)}".encode())
        # Для моделей с внешними данными их размер/mtime тоже часть версии.
        if data_files:
            for name, size, mtime_ns in data_stats:
                digest.update(f"|{name}|{size}|{mtime_ns}".encode())
        value = digest.hexdigest()[:12]
        if spec.known_version and spec.known_weights_sha1 and value != spec.known_version:
            # mtime скопированной модели другой — сверяем содержимое нужного
            # файла, чтобы бандл не выглядел как новая версия и не переиндексировал всё.
            hash_target: Path | None = None
            if spec.known_hash_kind == "data" and data_files:
                hash_target = data_files[0]
            elif spec.known_hash_kind == "weights":
                hash_target = weights
            if hash_target is not None:
                with hash_target.open("rb") as fh:
                    target_sha1 = hashlib.file_digest(fh, "sha1").hexdigest()
                if target_sha1 == spec.known_weights_sha1:
                    value = spec.known_version
        with _lock:
            _version_cache[cache_key] = (stat_key, value)
        return value
    except OSError:
        return "unknown"


def _load_session_locked(root: Path | None, threads: int, spec: ModelSpec):
    """Загрузить/переиспользовать сессию. Вызывается под ``_lock``."""
    global _session, _config, _loaded_dir, _loaded_version, _version_stat
    base = str(root or model_dir(spec))
    version = model_version(root, spec)
    key = (spec.space, base)
    entry = _sessions.get(key)
    if entry is not None and entry[2] == version:
        return entry
    if entry is not None:
        _sessions.pop(key, None)
    if not is_available(root, spec):
        raise OnnxEmbeddingUnavailable(
            f"модель {spec.display_name} не найдена: {base}"
        )
    try:
        import json

        import onnxruntime as ort

        weights, config_path = model_files(root, spec)
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, min(8, threads))
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(weights), sess_options=options, providers=[("CPUExecutionProvider", {})]
        )
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise OnnxEmbeddingUnavailable(
            f"не удалось загрузить {spec.display_name} ONNX: {exc}"
        ) from exc
    entry = (session, config, version)
    _sessions[key] = entry
    if spec is DEFAULT_SPEC:
        _session, _config, _loaded_dir, _loaded_version = session, config, base, version
        weights, config_path = model_files(root, spec)
        try:
            stat = weights.stat()
            _version_stat = (str(weights), stat.st_size, stat.st_mtime_ns)
        except OSError:
            _version_stat = None
    logger.info("%s ONNX загружен: %s (версия %s)", spec.display_name, base, version)
    return entry


def init_session(root: Path | None = None, threads: int = 4, spec=None):
    """Загрузить сессию указанной модели (по умолчанию DINOv2)."""
    spec = get_spec(spec)
    with _lock:
        return _load_session_locked(root, threads, spec)[0]


def preprocess(image: Image.Image, cfg: dict):
    """Препроцессинг изображения по preprocessor_config.json.

    DINOv2: resize короткой стороны до 256 + center crop 224×224.
    DINOv3: resize сразу к size.height × size.width (224×224), без crop.
    """
    import numpy as np

    size_cfg = cfg.get("size") or {}
    resample = (
        Image.Resampling.BICUBIC
        if cfg.get("resample", 3) >= 3
        else Image.Resampling.BILINEAR
    )
    short_edge = size_cfg.get("shortest_edge")
    if short_edge:
        short = int(short_edge)
        w, h = image.size
        scale = short / min(w, h)
        image = image.resize(
            (max(short, round(w * scale)), max(short, round(h * scale))),
            resample,
        )
        crop = cfg.get("crop_size") or {}
        if crop:
            cw = int(crop.get("width") or crop.get("short_size") or image.size[0])
            ch = int(crop.get("height") or crop.get("short_size") or image.size[1])
            w, h = image.size
            left = (w - cw) // 2
            top = (h - ch) // 2
            image = image.crop((left, top, left + cw, top + ch))
    else:
        # DINOv3ViTImageProcessor: size={"height":224,"width":224},
        # default_to_square=true, до resize выполняется rescale, затем normalize.
        tw = int(size_cfg.get("width") or size_cfg.get("height") or 224)
        th = int(size_cfg.get("height") or size_cfg.get("width") or tw)
        image = image.resize((tw, th), resample)
        crop = cfg.get("crop_size") or {}
        if crop and (crop.get("width") or crop.get("height")):
            cw = int(crop.get("width") or tw)
            ch = int(crop.get("height") or th)
            w, h = image.size
            left = (w - cw) // 2
            top = (h - ch) // 2
            image = image.crop((left, top, left + cw, top + ch))

    arr = np.asarray(image, dtype=np.float32).transpose(2, 0, 1)[None]
    if "rescale_factor" in cfg:
        arr = arr * float(cfg["rescale_factor"])
    else:
        arr = arr / 255.0
    if cfg.get("do_normalize"):
        mean = np.array(cfg.get("image_mean", [0.485, 0.456, 0.406]), dtype=np.float32)[None, :, None, None]
        std = np.array(cfg.get("image_std", [0.229, 0.224, 0.225]), dtype=np.float32)[None, :, None, None]
        arr = (arr - mean) / std
    return np.ascontiguousarray(arr)


def encode_images(images: list[Image.Image], root: Path | None = None, threads: int = 4, spec=None):
    import numpy as np

    spec = get_spec(spec)
    if not images:
        return []
    with _lock:
        session, cfg, _version = _load_session_locked(root, threads, spec)
        assert cfg is not None
        batch = np.concatenate([preprocess(im, cfg) for im in images], axis=0)
        try:
            output = session.run([spec.output_name], {"pixel_values": batch})[0]
        except Exception as exc:
            raise OnnxEmbeddingUnavailable(
                f"инференс {spec.display_name} не удался: {exc}"
            ) from exc
    vectors = output[:, 0, :] if output.ndim == 3 else output
    vectors = vectors.astype(np.float32)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(norms, 1e-9)


def encode_file(path: str | Path, root: Path | None = None, threads: int = 4, spec=None):
    spec = get_spec(spec)
    source = Path(path)
    try:
        with Image.open(source) as opened:
            img = ImageOps.exif_transpose(opened).convert("RGB")
        return encode_images([img], root, threads, spec=spec)[0]
    except OnnxEmbeddingUnavailable:
        raise
    except Exception as exc:
        raise OnnxEmbeddingUnavailable(f"не удалось прочитать {source}: {exc}") from exc


def unload(spec=None) -> None:
    """Выгрузить сессии (все или указанного пространства)."""
    global _session, _config, _loaded_dir, _loaded_version, _version_stat
    with _lock:
        if spec is None:
            _sessions.clear()
            _version_cache.clear()
            _session = _config = _loaded_dir = _loaded_version = _version_stat = None
            return
        target = get_spec(spec)
        for key in [k for k in _sessions if k[0] == target.space]:
            _sessions.pop(key, None)
        if target is DEFAULT_SPEC:
            _session = _config = _loaded_dir = _loaded_version = _version_stat = None
