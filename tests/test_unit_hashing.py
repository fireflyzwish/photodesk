"""Unit-тесты для app.hashing (чистые функции)."""

from pathlib import Path

from app.hashing import dhash_file, group_exact, hamming, min_hamming, sha256_file
from PIL import Image


def test_sha256_file(tmp_path: Path):
    f = tmp_path / "a.txt"
    f.write_text("hello", encoding="utf-8")
    h = sha256_file(str(f))
    assert isinstance(h, str) and len(h) == 64


def test_sha256_missing():
    assert sha256_file("/no/such/file") is None


def test_dhash_file(tmp_path: Path):
    img = tmp_path / "img.jpg"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(img, "JPEG")
    hashes = dhash_file(str(img))
    assert isinstance(hashes, list) and len(hashes) == 4
    assert all(isinstance(h, str) and len(h) == 16 for h in hashes)


def test_dhash_missing():
    assert dhash_file("/no/such/img.jpg") is None


def test_hamming_equal():
    h = "0" * 16
    assert hamming(h, h) == 0


def test_hamming_differs():
    assert hamming("0" * 16, "f" * 16) == 64


def test_min_hamming():
    assert min_hamming(["0" * 16], ["f" * 16]) == 64
    assert min_hamming(["0" * 16], ["0" * 16]) == 0


def test_group_exact():
    groups = group_exact([("a", "h1"), ("b", "h1"), ("c", "h2")])
    assert len(groups) == 1
    assert sorted(groups[0]) == ["a", "b"]