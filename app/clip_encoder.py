"""CLIP-энкодер (T5.4). Зависимости опциональны."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

try:
    import onnxruntime as ort
    _ORT_AVAILABLE = True
except Exception:
    ort = None
    _ORT_AVAILABLE = False


class ClipEncoder:
    def __init__(self, model_path: str | None = None):
        self._session = None
        self._available = _ORT_AVAILABLE
        if _ORT_AVAILABLE and model_path:
            providers = ["CPUExecutionProvider"]
            # пробуем GPU-провайдеры (T5.5)
            available = ort.get_available_providers()
            for p in ("CUDAExecutionProvider", "OpenVINOExecutionProvider", "DmlExecutionProvider"):
                if p in available:
                    providers.insert(0, p)
            try:
                self._session = ort.InferenceSession(model_path, providers=providers)
            except Exception:
                logger.debug("CLIP model load failed", exc_info=True)
                self._session = None
                self._available = False

    @staticmethod
    def is_available() -> bool:
        return _ORT_AVAILABLE

    def encode_text(self, text: str):
        if not self._available or self._session is None:
            return None
        # заглушка: реальный инференс зависит от модели
        return None

    def encode_image(self, path: str):
        if not self._available or self._session is None:
            return None
        return None