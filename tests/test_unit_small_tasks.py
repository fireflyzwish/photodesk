"""Мелкие задачи: сумма фото корня, дата папки, ленивый список, debounce поиска."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import Catalog  # noqa: E402
from app.fsutil import folder_date  # noqa: E402
from app.views.folder_tree import LIST_CHUNK, FolderTree  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_root_photo_total_counts_whole_subtree(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    root = str(tmp_path / "r")
    layout = {root: 0, os.path.join(root, "a"): 2, os.path.join(root, "a", "b"): 3, os.path.join(tmp_path, "other"): 9}
    cat.replace_root_scan(root, layout)
    assert cat.root_photo_total(root) == 5


def test_folder_date_is_positive_for_existing_folder(tmp_path):
    assert folder_date(str(tmp_path)) > 0
    assert folder_date(str(tmp_path / "missing")) == 0


def test_flat_list_is_filled_in_chunks_and_select_reaches_deep_item():
    folders = []
    for i in range(LIST_CHUNK * 2 + 50):
        folders.append({"path": f"/lib/f{i:05d}", "parent": "/lib", "name": f"f{i:05d}", "photo_count": 1})
    tree = FolderTree()
    tree.setMode("list")
    tree.rebuild(folders, "name", False)
    assert tree.topLevelItemCount() == LIST_CHUNK
    target = f"/lib/f{LIST_CHUNK * 2 + 10:05d}"
    tree.select_path(target)
    assert tree.currentItem() is not None
    assert tree.currentItem().data(0, int(Qt.ItemDataRole.UserRole)) == target


def test_worker_shutdown_cancels_active_scans(tmp_path):
    """При закрытии приложения активный скан получает отмену."""
    from app.workers import Worker

    w = Worker(str(tmp_path / "thumbs"))
    root = str(tmp_path / "root")
    with w._cancel_lock:
        w._active_scans.add(root)
    w.shutdown()
    assert w._shutdown is True
    with w._cancel_lock:
        assert root in w._cancel_scan


def test_worker_scan_is_noop_after_shutdown(tmp_path):
    """После shutdown скан не начинается и не открывает БД."""
    from app.workers import Worker

    w = Worker(str(tmp_path / "thumbs"))
    w.shutdown()
    cancelled = []
    w.scanCancelled.connect(cancelled.append)
    w._scan(str(tmp_path), True)
    assert cancelled == [str(tmp_path)]
    assert w._catalog is None


def test_search_is_debounced_but_clearing_is_immediate(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        calls = []
        win._search_ctrl.schedule = lambda text, *a, **k: calls.append(text)  # type: ignore[method-assign]
        orig_load = win._load_overview
        win._load_overview = lambda: calls.append("")  # type: ignore[method-assign]
        win.search.setText("abc")
        assert calls == []  # пауза после ввода
        win._flush_search()
        assert calls == ["abc"]
        calls.clear()
        win.search.setText("")
        assert calls == [""]  # очистка применяется сразу
        win._load_overview = orig_load
    finally:
        win.close()


def test_search_filters_extensions_before_limit(tmp_path):
    cat = Catalog(tmp_path / "c.db")
    folder = str(tmp_path / "f")
    junk = [{"path": os.path.join(folder, f"a{i}.txt"), "folder": folder, "name": f"a{i}.txt", "size": 1, "mtime": 1} for i in range(5)]
    good = [{"path": os.path.join(folder, f"z{i}.jpg"), "folder": folder, "name": f"z{i}.jpg", "size": 1, "mtime": 1} for i in range(3)]
    cat.upsert_photos(junk + good)
    rows = cat.search_photos("", "name", False, limit=2, exts={".jpg"})
    assert [r["name"] for r in rows] == ["z0.jpg", "z1.jpg"]
    rows = cat.search_photos("z", "name", False, limit=10, exts={".jpg"})
    assert len(rows) == 3


def test_thumb_queue_is_bounded_and_keeps_newest(tmp_path):
    import time

    from app.workers import MAX_QUEUED_THUMBS, Worker

    w = Worker(str(tmp_path / "thumbs"))
    try:
        w._process_thumb_task = lambda *a: time.sleep(0.3)  # медленная генерация
        cancelled = []
        w.thumbCancelled.connect(cancelled.append)
        total = MAX_QUEUED_THUMBS + 200
        for i in range(total):
            w.makeThumb(f"/lib/img{i}.jpg", str(tmp_path / f"d{i}.jpg"), 256)
        assert len(w._futs) <= MAX_QUEUED_THUMBS + 4  # + задачи, уже работающие в пуле
        assert len(cancelled) >= 150
        assert f"/lib/img{total - 1}.jpg" in w._futs  # самый новый запрос остался
        assert "/lib/img4.jpg" not in w._futs  # самый старый из ожидающих снят (0–3 уже выполняются)
    finally:
        w.shutdown()


def test_as_int_handles_malformed_ini_value():
    from app.config import as_int

    assert as_int("42") == 42
    assert as_int(" 7 ") == 7
    assert as_int("not-a-number", 10) == 10
    assert as_int(None, 5) == 5
    assert as_int("", 3) == 3


def test_corrupted_page_shutdown_stops_scan_thread(tmp_path):
    from app.views.corrupted import CorruptedPhotosPage

    class _Cat:
        def count_in_scope(self, scope):
            return 0

    class _FakeThread:
        def __init__(self):
            self.stopped = False
            self.waited = None

        def isRunning(self):
            return True

        def stop(self):
            self.stopped = True

        def wait(self, ms):
            self.waited = ms
            return True

    page = CorruptedPhotosPage(_Cat(), str(tmp_path / "thumbs"))
    fake = _FakeThread()
    page._thread = fake
    page.shutdown()
    assert fake.stopped
    assert fake.waited == 5000
    assert page._thread is None
    page.deleteLater()


def test_lsh_edges_find_planted_duplicates_and_match_exact_distance():
    import numpy as np
    from app.hashindex import compute_edges, lsh_edges

    rng = np.random.default_rng(7)
    n = 3000
    H = rng.integers(0, 2**63, size=(n, 4), dtype=np.uint64)
    # 300 пар-копий: тот же хеш с 2 переставленными битами в одном повороте
    for k in range(300):
        a, b = 2 * k, 2 * k + 1
        H[b] = H[a]
        H[b, 0] ^= np.uint64(0b11 << (k % 60))
    idx = np.arange(n)
    ii, jj, dd = lsh_edges(H, idx, 7)
    found = set(zip(ii.tolist(), jj.tolist(), strict=False))
    planted = {(2 * k, 2 * k + 1) for k in range(300)}
    assert len(found & planted) >= 290
    # расстояния совпадают с точным перебором для найденных пар
    ei, ej, ed = compute_edges(H, 7, exact_limit=10**9)
    exact = {(int(a), int(b)): int(d) for a, b, d in zip(ei, ej, ed, strict=False)}
    for a, b, d in zip(ii.tolist(), jj.tolist(), dd.tolist(), strict=False):
        assert exact[(a, b)] == d
        assert 0 <= d <= 7


def test_task_queue_rows_are_stacked_without_overlap(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    win.resize(1200, 800)
    win.show()
    try:
        q = win._task_queue
        q.add_task("scan", "Обновление базы")
        q.update_task("scan", 12, 0, "data · пройдено папок: 12")
        q.add_task("hash", "Хеширование")
        q.update_task("hash", 960, 355014, "Обработано: 960 из 355 014")
        q.add_task("duplicates", "Поиск дубликатов")
        q.update_task("duplicates", 30, 62, "Индекс хешей · обработано: 30 из 62")
        app.processEvents()

        rows = list(q._tasks.values())
        assert len(rows) == 3
        for prev, cur in zip(rows, rows[1:], strict=False):
            assert cur.geometry().top() >= prev.geometry().bottom()
        for row in rows:
            assert row.height() in (56, 64)
            assert row.cancel.width() >= 26 and row.cancel.height() >= 26
            assert row.bar.height() == 6
            assert row.spinner.width() == 16 and row.spinner.height() == 16
        assert q._tasks["duplicates"].percent.text() == "48%"
        assert q._tasks["hash"].bar.isTextVisible() is False

        q._on_toggle()
        app.processEvents()
        assert q.height() <= 42  # свёрнуто: только шапка
        q._on_toggle()
        app.processEvents()

        for key in list(q._tasks):
            q.remove_task(key)
        app.processEvents()
        assert q.isHidden()
    finally:
        win.close()


def test_empty_search_hides_all_folders(tmp_path):
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        root = str(tmp_path / "lib")
        win.catalog.replace_root_scan(root, {root: 1})
        win._search_text = "no-such-file"
        win._search_folders = set()
        win._search_match_counts = {}
        assert win._visible_folders() == []
    finally:
        win.close()


def test_keymap_is_applied_to_actions(tmp_path):
    from PySide6.QtGui import QKeySequence

    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        win.settings.setValue("keymap/open_folder", "Ctrl+Shift+O")
        win.settings.sync()
        win._apply_keymap()
        assert win._key_actions["open_folder"].shortcut() == QKeySequence("Ctrl+Shift+O")
    finally:
        win.close()
