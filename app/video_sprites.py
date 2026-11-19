"""Генерация timeline-sprites для видео (T1.6). Использует ffmpeg (CLI)."""

from __future__ import annotations

import logging
import os
import subprocess

logger = logging.getLogger(__name__)


def generate_sprite(video_path: str, out_path: str, frames: int = 10, thumb_w: int = 160) -> bool:
    """Создать sprite из N равномерно распределённых кадров видео.

    Возвращает True при успехе. Требует ffmpeg в PATH.
    """
    if not os.path.exists(video_path):
        return False
    cols = max(1, int(frames ** 0.5))
    rows = (frames + cols - 1) // cols
    # ffmpeg select: каждые K-й кадр; tile в сетку
    vf = (
        f"select=not(mod(n\\,{max(1, frames)})),"
        f"scale={thumb_w}:-1,"
        f"tile={cols}x{rows}"
    )
    cmd = [
        "ffmpeg", "-y", "-i", video_path,
        "-vf", vf,
        "-frames:v", "1",
        "-q:v", "5",
        out_path,
    ]
    try:
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        return os.path.exists(out_path)
    except Exception:
        logger.debug("sprite generation failed: %s", video_path, exc_info=True)
        return False


def sprite_path_for(video_path: str, thumbs_dir: str) -> str:
    import hashlib
    key = hashlib.sha1(video_path.encode()).hexdigest()[:16]
    return os.path.join(thumbs_dir, f"{key}.sprite.jpg")