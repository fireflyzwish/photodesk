"""Фоновый запуск тяжёлых пунктов меню (F.11)."""

import time

import pytest
from app.main_window import MainWindow
from PySide6.QtWidgets import QApplication, QMessageBox

_APP = None


@pytest.fixture(autouse=True)
def _qapp():
    global _APP
    if QApplication.instance() is None:
        _APP = QApplication([])


def _pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.instance().processEvents()
        time.sleep(0.01)


def test_compress_old_thumbs_does_not_block_ui(tmp_path, monkeypatch):
    import app.imaging

    win = MainWindow(tmp_path / "data")
    try:
        def slow_compress(_dir, days=30):
            time.sleep(0.3)
            return 7

        monkeypatch.setattr(app.imaging, "compress_old_thumbs", slow_compress)
        started = time.perf_counter()
        win._compress_old_thumbs()
        assert time.perf_counter() - started < 0.1
        _pump(0.6)
        assert "7" in win.statusBar().currentMessage()
    finally:
        win.close()


def test_renamed_folders_dialog_appears_after_background_scan(tmp_path, monkeypatch):
    win = MainWindow(tmp_path / "data")
    try:
        def slow_scan(_root):
            time.sleep(0.3)
            return [("/old", "/new")]

        messages: list[str] = []
        monkeypatch.setattr(
            win.catalog, "detect_renamed_folders", slow_scan
        )
        monkeypatch.setattr(
            QMessageBox, "information", lambda *a, **k: messages.append(str(a[2]))
        )
        win._current_folder = "/root"

        started = time.perf_counter()
        win._detect_renamed_folders()
        assert time.perf_counter() - started < 0.1
        assert messages == []
        _pump(0.6)
        assert messages and "→" in messages[-1]
    finally:
        win.close()


def test_menu_job_failure_is_reported(tmp_path, monkeypatch):
    import app.imaging

    win = MainWindow(tmp_path / "data")
    try:
        def broken(_dir, days=30):
            raise RuntimeError("disk error")

        warnings: list[str] = []
        monkeypatch.setattr(app.imaging, "compress_old_thumbs", broken)
        monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warnings.append(str(a[2])))
        win._compress_old_thumbs()
        _pump(0.4)
        assert warnings and "disk error" in warnings[-1]
    finally:
        win.close()
