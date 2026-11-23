"""SigLIP 2: загрузка модели, инференс и корректная деградация."""

import os
import sys
from pathlib import Path

import pytest
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import siglip  # noqa: E402

HAS_MODEL = siglip.is_available()


@pytest.mark.skipif(not HAS_MODEL, reason="модель SigLIP 2 не скачана")
def test_siglip_encodes_and_classifies(tmp_path):
    path = tmp_path / "img.jpg"
    Image.new("RGB", (320, 240), (70, 130, 200)).save(path)
    result = siglip.encode_file(path)
    assert result.embedding.shape == (siglip.EMBEDDING_DIM,)
    assert 0.99 <= float((result.embedding**2).sum()) <= 1.01
    assert abs(sum(result.probs.values()) - 1.0) < 1e-3
    assert result.label in result.probs
    assert 0.0 <= result.confidence <= 1.0


@pytest.mark.skipif(not HAS_MODEL, reason="модель SigLIP 2 не скачана")
def test_siglip_batch_and_version_stable():
    images = [Image.new("RGB", (128, 96), (i * 30, 60, 90)) for i in range(2)]
    results = siglip.encode_images(images)
    assert len(results) == 2
    v1 = siglip.model_version()
    assert len(v1) == 12 and siglip.model_version() == v1


def test_embedding_store_is_versioned(tmp_path):
    import numpy as np
    from app.catalog import Catalog

    cat = Catalog(tmp_path / "c.db", tmp_path / "sim.db")
    v1 = np.array([1.0, 2.0, 3.0], dtype=np.float32)
    cat.upsert_embeddings([
        ("/a.jpg", "siglip2_explicit", "repo", "v1", 3, 100, v1.tobytes(),
         '{"Normal": 0.9}')
    ])
    assert np.allclose(cat.get_space_embedding("/a.jpg", "siglip2_explicit", "v1"), v1)
    assert cat.paths_with_embedding(["/a.jpg", "/b.jpg"], "siglip2_explicit", "v1") == {"/a.jpg"}
    assert cat.embedding_stats("siglip2_explicit", "v1")["count"] == 1
    # другая версия модели — другая строка, старая не затирается
    v2 = np.array([4.0, 5.0, 6.0], dtype=np.float32)
    cat.upsert_embeddings([
        ("/a.jpg", "siglip2_explicit", "repo", "v2", 3, 100, v2.tobytes(), None)
    ])
    assert cat.embedding_stats("siglip2_explicit")["count"] == 2
    cat.delete_embeddings(["/a.jpg"])
    assert cat.embedding_stats("siglip2_explicit")["count"] == 0


def test_siglip_missing_model_is_graceful(tmp_path):
    missing = tmp_path / "no-model"
    assert not siglip.is_available(missing)
    with pytest.raises(siglip.SiglipUnavailable):
        siglip.encode_images([Image.new("RGB", (16, 16))], path=missing)


@pytest.mark.skipif(not HAS_MODEL, reason="модель SigLIP 2 не скачана")
def test_siglip_broken_file_is_graceful(tmp_path):
    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not an image")
    with pytest.raises(siglip.SiglipUnavailable):
        siglip.encode_file(bad)
