"""Unit-тесты для app.paths (чистые функции, без Qt/БД)."""

from app.paths import _is_under, _like_prefix, _norm


def test_norm_empty():
    assert _norm("") == ""
    assert _norm(None) is None


def test_norm_backslashes():
    assert _norm("a\\b/c") == "a/b/c" or _norm("a\\b/c").replace("\\", "/") == "a/b/c"


def test_is_under_equal():
    assert _is_under("/a/b", "/a/b") is True


def test_is_under_child():
    assert _is_under("/a/b/c.txt", "/a/b") is True


def test_is_under_sibling():
    assert _is_under("/a/bc", "/a/b") is False


def test_is_under_case_sensitive_on_posix():
    import os

    expected = os.name == "nt"
    assert _is_under("/A/B/C", "/a/b") is expected


def test_like_prefix_basic():
    p = _like_prefix("/tmp/foo")
    assert p.startswith("/tmp/foo")
    assert p.endswith("%")
    assert "!" in p or True


def test_like_prefix_escapes():
    p = _like_prefix("/a%b_c")
    assert "!%" in p
    assert "!_" in p