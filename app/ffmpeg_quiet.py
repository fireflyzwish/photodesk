"""Тихий режим для FFmpeg: убираем поток ошибок libav в консоли.

OpenCV (cv2.VideoCapture) и Qt Multimedia каждый несут свою копию FFmpeg.
На битых/недокачанных видео libav печатает в stderr сотни строк вида
``[h264 @ ...] Invalid NAL unit size`` и ``[mov,mp4,...] partial file``.
Пользователю они не нужны: приложение и так обрабатывает сбой кадра
(``thumbFailed`` / ошибка плеера).

Меняем глобальный обработчик логов libav на пустой. Уровень логирования
OpenCV может переустанавливать сам, а вот callback не трогает — поэтому
гасим именно его. Вызывать после загрузки библиотек (для Qt — после
создания QMediaPlayer, когда плагин FFmpeg уже поднят).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import glob
import logging
import sysconfig
from pathlib import Path

logger = logging.getLogger(__name__)

# AV_LOG_QUIET из libavutil/log.h
_AV_LOG_QUIET = -8

# void av_log_callback(void *avcl, int level, const char *fmt, va_list vl)
_LogCallback = ctypes.CFUNCTYPE(
    None, ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p
)


def _ignore_log(_avcl, _level, _fmt, _vl):
    return None


_callback = _LogCallback(_ignore_log)
# path (или имя) → загруженная библиотека; держим ссылки, чтобы не выгрузились
_configured: dict[str, ctypes.CDLL] = {}
# список путей считается один раз: find_library/glob недёшевы для вызова
# из каждого потока генерации превью
_candidates_cache: list[str] | None = None


def _candidate_paths():
    """Возможные расположения libavutil в venv (Linux/Windows/macOS) и системе."""
    seen: set[str] = set()
    try:
        purelib = Path(sysconfig.get_paths().get("purelib", ""))
    except Exception:
        purelib = None
    patterns: list[str] = []
    if purelib and purelib.is_dir():
        patterns += [
            str(purelib / "opencv_python.libs" / "libavutil*.so*"),
            str(purelib / "cv2" / "libavutil*.so*"),
            str(purelib / "PySide6" / "Qt" / "lib" / "libavutil.so*"),
            str(purelib / "PySide6" / "Qt" / "lib" / "libavutil*.dylib"),
            str(purelib / "PySide6" / "Qt" / "bin" / "avutil*.dll"),
            str(purelib / "PySide6" / "Qt" / "bin" / "libavutil*.dll"),
        ]
    for pattern in patterns:
        for path in glob.glob(pattern):
            if path not in seen:
                seen.add(path)
                yield path
    system = ctypes.util.find_library("avutil")
    if system and system not in seen:
        yield system


def suppress_ffmpeg_logs() -> int:
    """Погасить логи libav во всех найденных копиях FFmpeg.

    Идемпотентно: уже настроенные библиотеки повторно не трогаем, а
    неудавшиеся (например, Qt-плагин ещё не загрузил зависимости) можно
    попробовать снова при следующем вызове. Возвращает число настроенных
    библиотек.
    """
    global _candidates_cache
    if _candidates_cache is None:
        _candidates_cache = list(_candidate_paths())
    count = 0
    for path in _candidates_cache:
        if path in _configured:
            count += 1
            continue
        try:
            # RTLD_GLOBAL есть не на всех платформах (Windows) — тогда 0
            lib = ctypes.CDLL(path, mode=getattr(ctypes, "RTLD_GLOBAL", 0))
        except OSError:
            # Qt-копия до инициализации плагина может не разрешить символы
            # OpenSSL — попробуем позже.
            continue
        try:
            lib.av_log_set_callback(_callback)
            lib.av_log_set_level(_AV_LOG_QUIET)
        except AttributeError:
            continue
        _configured[path] = lib
        count += 1
    if count:
        logger.debug("FFmpeg: подавлены логи libav (%d библиотек)", count)
    return count
