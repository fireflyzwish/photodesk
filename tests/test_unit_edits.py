"""Нативные pytest-тесты для app.imaging (apply_edits / export_edits)."""

from pathlib import Path

import pytest
from app.imaging import apply_edits, export_edits
from app.views.photo_export import PhotoExportThread
from PIL import Image
from PySide6.QtCore import QCoreApplication


def _make(path: Path):
    Image.new("RGB", (64, 48), (10, 20, 30)).save(path, "JPEG", quality=90)


def test_export_thread_emits_done_and_keeps_source(tmp_path: Path):
    src = tmp_path / "thread_src.jpg"
    _make(src)
    before = src.read_bytes()

    thread = PhotoExportThread(str(src), 90.0, False, False, None)
    result = {}

    def on_done(source, output, w, h):
        result.update(source=source, output=output, w=w, h=h)

    def on_failed(message):
        result["failed"] = message

    thread.done.connect(on_done)
    thread.failed.connect(on_failed)
    app = QCoreApplication.instance() or QCoreApplication([])
    thread.start()
    assert thread.wait(5000), "export thread should finish"
    app.processEvents()

    assert "failed" not in result, result
    assert result["source"] == str(src)
    assert result["w"] == 48 and result["h"] == 64
    assert Path(result["output"]).exists()
    assert result["output"] != str(src)
    assert src.read_bytes() == before, "original file must not be modified"


def test_apply_edits_noop(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    before = Image.open(src).size
    w, h, out = apply_edits(str(src), in_place=True)
    after = Image.open(src).size
    assert before == after
    assert (w, h) == (64, 48)
    assert out == str(src)


def test_apply_edits_rotate90(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    w, h, out = apply_edits(str(src), rotation=90, in_place=True)
    assert (w, h) == (48, 64)
    assert Path(out).exists()


def test_apply_edits_flip(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    w, h, out = apply_edits(str(src), flip_h=True, in_place=True)
    assert (w, h) == (64, 48)


def test_apply_edits_crop(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    w, h, out = apply_edits(str(src), crop=(0, 0, 32, 24), in_place=True)
    assert (w, h) == (32, 24)


def test_apply_edits_unsupported(tmp_path: Path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    with pytest.raises(ValueError):
        apply_edits(str(src))


def test_export_edits_non_destructive(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    before_size = src.stat().st_size
    w, h, out = export_edits(str(src), rotation=90)
    # оригинал не тронут
    assert src.stat().st_size == before_size
    assert Path(out).exists() and out != str(src)
    assert (w, h) == (48, 64)
    # оригинал остался 64x48
    assert Image.open(src).size == (64, 48)

def test_export_edits_never_overwrites_previous_result(tmp_path: Path):
    src = tmp_path / "a.jpg"
    _make(src)
    _w, _h, first = export_edits(str(src), rotation=90)
    _w, _h, second = export_edits(str(src), rotation=180)
    assert first != second
    assert Path(first).exists() and Path(second).exists()
    assert Path(second).name == "a_edited-2.jpg"
