"""Unit-тесты генерации timeline-sprites (T1.6)."""

import os
import subprocess
import tempfile
from pathlib import Path

from app.video_sprites import generate_sprite, sprite_path_for


def _make_video(path: Path):
    # генерируем 2-секундное тестовое видео через ffmpeg
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=2:size=320x240:rate=10",
         "-c:v", "libx264", str(path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
    )


def test_generate_sprite(tmp_path: Path):
    vid = tmp_path / "t.mp4"
    _make_video(vid)
    out = tmp_path / "sprite.jpg"
    ok = generate_sprite(str(vid), str(out), frames=4)
    assert ok, "sprite не создан"
    assert out.exists() and out.stat().st_size > 0


def test_sprite_path_for():
    p = sprite_path_for("/a/b.mp4", "/tmp/thumbs")
    assert p.endswith(".sprite.jpg")