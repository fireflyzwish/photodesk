"""DINOv2 ONNX: инференс, фоновый индексатор и персистентность."""

import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import onnx_embeddings as ml  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.ml_indexer import MlIndexer  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])
HAS_MODEL = ml.is_available()


@pytest.mark.skipif(not HAS_MODEL, reason="ONNX-модель DINOv2 не скачана")
def test_dino_encodes_normalized_384(tmp_path):
    path = tmp_path / "img.jpg"
    Image.new("RGB", (320, 240), (30, 120, 200)).save(path)
    vector = ml.encode_file(path)
    assert vector.shape == (ml.DIM,)
    assert 0.99 <= float(np.linalg.norm(vector)) <= 1.01
    assert len(ml.model_version()) == 12


def test_dino_missing_model_is_graceful(tmp_path):
    missing = tmp_path / "no-model"
    assert not ml.is_available(missing)
    with pytest.raises(ml.OnnxEmbeddingUnavailable):
        ml.encode_file(tmp_path / "x.jpg", root=missing)


def _seed(catalog: Catalog, folder: Path, count: int = 3):
    photos = []
    for i in range(count):
        path = folder / f"{i}.jpg"
        Image.new("RGB", (64, 48), (i * 60, 90, 120)).save(path)
        st = path.stat()
        photos.append({"path": str(path), "folder": str(folder), "name": path.name,
                       "size": st.st_size, "mtime": int(st.st_mtime)})
    catalog.upsert_photos(photos)
    return photos


def test_indexer_stores_and_skips_existing(tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    _seed(catalog, folder)

    calls = []

    def fake_encode(images, **kwargs):
        calls.append(len(images))
        return np.ones((len(images), ml.DIM), dtype=np.float32) / np.sqrt(ml.DIM)

    monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(ml, "model_version", lambda *a, **k: "testver")
    monkeypatch.setattr(ml, "encode_images", fake_encode)

    indexer = MlIndexer(catalog)
    indexer.start()
    assert indexer._thread is not None
    indexer._thread.join(timeout=30)
    assert not indexer.running
    assert calls
    stats = catalog.embedding_stats(ml.SPACE, "testver")
    assert stats["count"] == 3
    assert stats["dim_min"] == ml.DIM

    second = MlIndexer(catalog)
    second.start()
    assert second._thread is not None
    second._thread.join(timeout=30)
    assert second.skipped == 3
    assert second.indexed == 0


def test_progress_due_thresholds():
    from app.ml_indexer import _progress_due

    # порог по числу файлов срабатывает только если прошло >= MIN_INTERVAL
    assert _progress_due(1000, 0, 0.0) is False
    assert _progress_due(1000, 0, 0.2) is True
    assert _progress_due(999, 0, 0.2) is False
    # по таймеру — в любом случае
    assert _progress_due(10, 0, 0.5) is True


def test_indexer_emits_progress_total_and_final_partial_batch(tmp_path, monkeypatch):
    from app import ml_indexer as mi

    folder = tmp_path / "photos"
    folder.mkdir()
    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    _seed(catalog, folder, count=3)
    monkeypatch.setattr(mi.ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(mi.ml, "model_version", lambda *a, **k: "testver")
    monkeypatch.setattr(
        mi.ml, "encode_images",
        lambda images, **k: np.ones((len(images), mi.ml.DIM), dtype=np.float32) / np.sqrt(mi.ml.DIM),
    )
    indexer = MlIndexer(catalog)
    seen: list[tuple[int, int, str]] = []
    indexer.progressChanged.connect(lambda d, t, s: seen.append((d, t, s)))
    indexer.start()
    assert indexer._thread is not None
    indexer._thread.join(timeout=30)
    QApplication.instance().processEvents()
    assert not indexer.running
    assert seen, "прогресс должен отправляться"
    # прогресс считается как обработано / всего фото в библиотеке
    assert all(total == 3 for _, total, _ in seen), seen
    done, total, text = seen[-1]
    assert (done, total) == (3, 3)
    assert "3 новых" in text and "0 готово" in text


def test_indexer_progress_updates_during_skip_stretch(tmp_path, monkeypatch):
    from app import ml_indexer as mi

    folder = tmp_path / "photos"
    folder.mkdir()
    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    _seed(catalog, folder, count=5)
    monkeypatch.setattr(mi.ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(mi.ml, "model_version", lambda *a, **k: "testver")
    monkeypatch.setattr(
        mi.ml, "encode_images",
        lambda images, **k: np.ones((len(images), mi.ml.DIM), dtype=np.float32) / np.sqrt(mi.ml.DIM),
    )
    first = MlIndexer(catalog)
    first.start()
    first._thread.join(timeout=30)

    # Ускоряем эмит прогресса, чтобы увидеть обновления на участке только
    # готовых файлов (без новых батчей).
    monkeypatch.setattr(mi, "PROGRESS_EMIT_EVERY", 1)
    monkeypatch.setattr(mi, "PROGRESS_EMIT_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(mi, "PROGRESS_EMIT_INTERVAL", 999.0)
    second = MlIndexer(catalog)
    seen: list[tuple[int, int, str]] = []
    second.progressChanged.connect(lambda d, t, s: seen.append((d, t, s)))
    second.start()
    second._thread.join(timeout=30)
    QApplication.instance().processEvents()
    assert second.skipped == 5 and second.indexed == 0
    assert len(seen) >= 5, f"ожидались промежуточные обновления: {seen}"
    assert all(total == 5 for _, total, _ in seen), seen
    dones = [d for d, _, _ in seen]
    assert dones == sorted(dones) and dones[-1] == 5
    assert "0 новых · 5 готово" in seen[-1][2]


def test_indexer_cancel_stops_quickly(tmp_path, monkeypatch):
    folder = tmp_path / "photos"
    folder.mkdir()
    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    _seed(catalog, folder, count=20)
    monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(ml, "model_version", lambda *a, **k: "testver")
    monkeypatch.setattr(
        ml, "encode_images",
        lambda images, **k: np.ones((len(images), ml.DIM), dtype=np.float32),
    )
    indexer = MlIndexer(catalog)
    indexer.start()
    indexer.stop()
    assert indexer.stop_and_wait(10.0)
