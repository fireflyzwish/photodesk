"""DINOv3: реестр моделей, индексатор, поиск и настройки."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import onnx_embeddings as ml
from app.catalog import Catalog
from app.ml_indexer import MlIndexer
from PySide6.QtWidgets import QApplication

app = QApplication.instance() or QApplication([])


def _seed(catalog: Catalog, folder: Path, count: int = 2):
    folder.mkdir(exist_ok=True)
    photos = []
    for i in range(count):
        path = folder / f"{i}.jpg"
        Image.new("RGB", (64, 48), (i * 60, 90, 120)).save(path)
        st = path.stat()
        photos.append({"path": str(path), "folder": str(folder), "name": path.name,
                       "size": st.st_size, "mtime": int(st.st_mtime)})
    catalog.upsert_photos(photos)
    return photos


def test_dinov3_registry_and_model_resolution(tmp_path, monkeypatch):
    assert ml.DINOV3.space == "dinov3_small"
    assert ml.DINOV3.dim == 384
    assert ml.resolve_spec("dinov3") is ml.DINOV3
    assert ml.normalize_space("dinov3_vits16") == "dinov3_small"
    assert ml.resolve_spec("semantic", None) is None
    assert "dinov3_small" in ml.SPACES

    root = tmp_path / "d3-model"
    (root / "onnx").mkdir(parents=True)
    (root / "onnx" / "model_int8.onnx").write_bytes(b"fake")
    (root / "preprocessor_config.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PHOTODESK_DINOV3_DIR", str(root))
    assert ml.model_dir(ml.DINOV3) == root
    weights, cfg = ml.model_files(spec=ml.DINOV3)
    assert weights.name == "model_int8.onnx"
    assert cfg == root / "preprocessor_config.json"
    assert ml.is_available(spec=ml.DINOV3)
    # Неизвестное пространство не роняет приложение.
    assert ml.is_available(spec="unknown-space") is False


@pytest.mark.skipif(not ml.is_available(spec=ml.DINOV3), reason="Модель DINOv3 не скачана")
def test_dinov3_encodes_normalized_384(tmp_path):
    path = tmp_path / "img.jpg"
    Image.new("RGB", (320, 240), (30, 120, 200)).save(path)
    vector = ml.encode_file(path, spec=ml.DINOV3)
    assert vector.shape == (ml.DINOV3.dim,) == (384,)
    assert 0.99 <= float(np.linalg.norm(vector)) <= 1.01
    assert len(ml.model_version(spec=ml.DINOV3)) == 12
    assert ml.model_version(spec=ml.DINOV3) == "7fb3dc7c11bf"


def test_dinov3_preprocess_shapes():
    img = Image.new("RGB", (320, 240), (10, 20, 30))
    cfg_v2 = {
        "size": {"shortest_edge": 256},
        "crop_size": {"width": 224, "height": 224},
        "do_normalize": True,
        "image_mean": [0.485, 0.456, 0.406],
        "image_std": [0.229, 0.224, 0.225],
        "resample": 3,
    }
    cfg_v3 = {
        "size": {"height": 224, "width": 224},
        "crop_size": None,
        "do_normalize": True,
        "rescale_factor": 1 / 255.0,
        "image_mean": [0.485, 0.456, 0.406],
        "image_std": [0.229, 0.224, 0.225],
        "resample": 2,
    }
    assert ml.preprocess(img, cfg_v2).shape == (1, 3, 224, 224)
    assert ml.preprocess(img, cfg_v3).shape == (1, 3, 224, 224)


def test_indexer_stores_dinov3_separately(tmp_path, monkeypatch):
    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    _seed(catalog, tmp_path / "photos", 3)
    monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
    monkeypatch.setattr(ml, "is_readable", lambda *a, **k: True)
    monkeypatch.setattr(ml, "model_version", lambda *a, **k: "v3test")

    def fake_encode(images, **kwargs):
        return np.ones((len(images), ml.DINOV3.dim), dtype=np.float32) / np.sqrt(ml.DINOV3.dim)

    monkeypatch.setattr(ml, "encode_images", fake_encode)
    # Пара строк DINOv2 не должна быть затронута индексацией DINOv3.
    folder = tmp_path / "photos"
    first = folder / "0.jpg"
    catalog.upsert_embeddings([(
        str(first), ml.DINOV2.space, ml.DINOV2.model_id, "v2", ml.DINOV2.dim,
        int(first.stat().st_mtime), first.stat().st_size, b"\0" * (384 * 4),
    )])

    indexer = MlIndexer(catalog, model_space="dinov3_small")
    indexer.start()
    assert indexer._thread is not None
    indexer._thread.join(timeout=30)
    assert not indexer.running
    stats = catalog.embedding_stats(ml.DINOV3.space, "v3test")
    assert stats["count"] == 3
    assert stats["dim_min"] == stats["dim_max"] == 384
    assert catalog.embedding_stats(ml.DINOV2.space, "v2")["count"] == 1

    second = MlIndexer(catalog, model_space="dinov3_small")
    second.start()
    assert second._thread is not None
    second._thread.join(timeout=30)
    assert second.skipped == 3 and second.indexed == 0


def test_duplicate_search_reads_dinov3_space(tmp_path, monkeypatch):
    from app.duplicate_search import DuplicateSearchController

    catalog = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    photos = _seed(catalog, tmp_path / "photos", 1)
    path = photos[0]["path"]
    st = Path(path).stat()
    vec = (np.ones(ml.DINOV3.dim, dtype=np.float32) / np.sqrt(ml.DINOV3.dim)).astype(np.float32)
    catalog.upsert_embeddings([(
        path, ml.DINOV3.space, ml.DINOV3.model_id, "v3", ml.DINOV3.dim,
        int(st.st_mtime), st.st_size, vec.tobytes(),
    )])
    calls: list[object] = []

    def fake_version(*args, **kwargs):
        calls.append(kwargs.get("spec"))
        return "v3"

    monkeypatch.setattr(ml, "model_version", fake_version)
    ctrl = DuplicateSearchController(catalog, str(tmp_path / "thumbs"))
    items = ctrl._load_or_compute_semantic(None, space=ml.DINOV3.space)
    assert len(items) == 1
    assert items[0]["embedding"].shape == (ml.DINOV3.dim,)
    assert calls and calls[-1] is ml.DINOV3

    ctrl._search_space = ml.DINOV3.space
    ctrl._emb_cache.clear()
    emb = ctrl._embedding(path)
    assert emb is not None and emb.shape == (ml.DINOV3.dim,)


def test_settings_offer_and_save_dinov3(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QComboBox, QDialog, QMessageBox

    win = MainWindow(tmp_path / "data")
    applied: list[str] = []
    try:
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)
        monkeypatch.setattr(win, "_apply_ml_model_space", lambda s: applied.append(s))

        def fake_exec(dialog):
            combo = dialog.findChild(QComboBox, "embeddingSpaceCombo")
            assert combo is not None
            idx = combo.findData("dinov3_small")
            assert idx >= 0, "DINOv3 должен быть в списке признаков"
            combo.setCurrentIndex(idx)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(QDialog, "exec", fake_exec)
        win._open_settings()
        assert str(win.settings.value("duplicates/embedding_space")) == "dinov3_small"
        assert str(win.settings.value("ml/model_space")) == "dinov3_small"
        assert applied == ["dinov3_small"]
    finally:
        win.close()


def test_switching_model_stops_running_other_model_and_starts_new(tmp_path, monkeypatch):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        monkeypatch.setattr(ml, "is_available", lambda *a, **k: True)
        monkeypatch.setattr(ml, "is_readable", lambda *a, **k: True)
        win.settings.setValue("ml/enabled", True)
        win.settings.setValue("ml/model_space", ml.DINOV3.space)

        class FakeIndexer:
            model_space = ml.DINOV2.space
            running = True

            def __init__(self):
                self.stops = 0
                self.starts = 0

            def stop(self):
                self.stops += 1

            def stop_and_wait(self, timeout=10.0):
                return True

            def set_model_space(self, space):
                self.model_space = space

            def start(self):
                self.starts += 1
                self.running = True

        fake = FakeIndexer()
        original = win._ml_indexer
        win._ml_indexer = fake
        win._ml_active = True

        try:
            win._apply_ml_model_space(ml.DINOV3.space)
            assert fake.stops == 1, "старая индексация DINOv2 должна быть отменена"
            assert fake.starts == 0
            assert win._ml_restart_requested is True

            # Поток DINOv2 завершился по отмене — должен стартовать уже DINOv3.
            fake.running = False
            win._on_ml_finished(True)
            assert fake.starts == 1
            assert fake.model_space == ml.DINOV3.space
            assert win._ml_active is True
        finally:
            win._ml_indexer = original
            win._ml_active = False
    finally:
        win.close()


def test_rebuild_ml_index_only_clears_selected_dino_space(tmp_path, monkeypatch):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        p = folder / "a.jpg"
        Image.new("RGB", (8, 8), (1, 2, 3)).save(p)
        win.catalog.upsert_photos([{
            "path": str(p), "folder": str(folder), "name": p.name,
            "size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
        }])
        st = p.stat()
        for space in (ml.DINOV2.space, ml.DINOV3.space):
            win.catalog.upsert_embeddings([(
                str(p), space, "model", "v", 384, int(st.st_mtime), st.st_size,
                b"\0" * (384 * 4),
            )])
        win.settings.setValue("ml/model_space", ml.DINOV3.space)
        win.settings.setValue("ml/enabled", True)
        started: list[bool] = []
        win._ml_active = False
        monkeypatch.setattr(win._ml_indexer, "start", lambda: started.append(True))
        win._rebuild_ml_index()
        assert win._ml_indexer.model_space == ml.DINOV3.space
        assert win.catalog.embedding_stats(ml.DINOV3.space)["count"] == 0
        assert win.catalog.embedding_stats(ml.DINOV2.space)["count"] == 1
        assert started == [True]
    finally:
        win.close()
