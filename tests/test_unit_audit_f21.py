"""Регрессионные тесты аудита F.21: состояние, восстановление, отмена, алгоритмы."""

import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import scan_settings  # noqa: E402
from app.backup_service import BackupService  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.config import as_bool  # noqa: E402
from app.duplicate_search import (  # noqa: E402
    DuplicateSearchController,
    SearchConfig,
    semantic_threshold_from_similarity,
)
from app.scan_controller import ScanController  # noqa: E402
from app.workers import Worker  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_as_bool_does_not_invert_false_from_ini():
    """QSettings в INI возвращает 'false' строкой; bool('false') — True."""
    assert as_bool("false") is False
    assert as_bool("False") is False
    assert as_bool("0") is False
    assert as_bool("off") is False
    assert as_bool("true") is True
    assert as_bool("1") is True
    assert as_bool(True) is True
    assert as_bool(None, True) is True
    assert as_bool("мусор", True) is True


def test_semantic_threshold_is_not_a_dhash_percentage():
    """Ползунок dHash не должен превращаться в косинус 0.50."""
    assert semantic_threshold_from_similarity(50.0) >= 0.80
    assert semantic_threshold_from_similarity(89.0) > semantic_threshold_from_similarity(50.0)
    assert semantic_threshold_from_similarity(-10.0) == semantic_threshold_from_similarity(0.0)
    assert semantic_threshold_from_similarity(1000.0) == semantic_threshold_from_similarity(100.0)


def test_cancel_emits_finished_even_from_early_return(tmp_path):
    """Отмена на любом этапе снимает блокировку контролов в UI."""
    cat = Catalog(tmp_path / "c.db")
    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    seen: list[bool] = []
    ctrl.finished.connect(lambda cancelled: seen.append(bool(cancelled)))

    gate = threading.Event()

    def blocked_load(*_args, **_kwargs):
        gate.wait(5)
        return []

    ctrl._load_or_compute_semantic = blocked_load
    ctrl.start(SearchConfig())
    deadline = time.monotonic() + 5
    while ctrl._thread is None or not ctrl._thread.is_alive():
        assert time.monotonic() < deadline, "поиск не стартовал"
        time.sleep(0.01)

    ctrl.stop()
    gate.set()
    assert ctrl.stop_and_wait(5), "поток поиска не завершился"
    app.processEvents()  # доставить отложенный сигнал finished в GUI-поток
    assert seen and seen[-1] is True, f"finished не испущен при отмене: {seen}"


def test_scan_folder_oserror_does_not_wipe_catalog(tmp_path, monkeypatch):
    """Непрочитанная папка не означает, что все её фото удалены."""
    worker = Worker(str(tmp_path / "thumbs"), str(tmp_path / "c.db"))

    calls: list[tuple] = []

    class FakeCatalog:
        def upsert_photos(self, photos):
            calls.append(("upsert", photos))

        def remove_missing_photos(self, folder, keep):
            calls.append(("remove", folder, keep))

    worker._catalog_obj = lambda: FakeCatalog()  # type: ignore[method-assign]

    def broken_scandir(_path):
        raise OSError("отключённая сетевая папка")

    monkeypatch.setattr("app.workers.os.scandir", broken_scandir)
    try:
        worker.scanFolder(str(tmp_path / "missing"))
    finally:
        worker.shutdown()
    assert calls == [], f"каталог изменён после ошибки чтения: {calls}"


def test_scan_controller_marks_full_scan_done(tmp_path):
    """Без mark_full_done полный скан запускался при каждом автозапуске."""

    class FakeSettings:
        def __init__(self):
            self.data: dict[str, object] = {}

        def value(self, key, default=None):
            return self.data.get(key, default)

        def setValue(self, key, value):
            self.data[key] = value

        def sync(self):
            pass

    settings = FakeSettings()
    root = str(tmp_path / "photos")

    class FakeCatalog:
        def list_roots(self):
            return [{"path": root, "mode": "always"}]

    dispatched: list[tuple[str, bool]] = []
    ctrl = ScanController(
        settings,
        FakeCatalog(),  # type: ignore[arg-type]
        lambda path, select=False, full=False: dispatched.append((path, full)),
    )
    ctrl.scan_all(None)

    assert dispatched == [(root, True)]
    times = scan_settings.last_full_times(settings)
    assert root in times and times[root] > 0


def test_replace_database_is_atomic_and_validates_source(tmp_path):
    """Восстановление не должно оставлять WAL/SHM и битый файл."""
    src = tmp_path / "backup.db"
    dest = tmp_path / "catalog.db"

    def make_db(path, value):
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE marker(v TEXT)")
            conn.execute("INSERT INTO marker VALUES(?)", (value,))
            conn.commit()
        finally:
            conn.close()

    make_db(src, "backup")
    make_db(dest, "current")
    # оставить WAL/SHM от предыдущей сессии
    for suffix in ("-wal", "-shm"):
        Path(str(dest) + suffix).write_bytes(b"stale")

    Catalog._replace_database(src, dest)

    conn = sqlite3.connect(dest)
    try:
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "backup"
    finally:
        conn.close()
    assert not Path(str(dest) + "-wal").exists()
    assert not Path(str(dest) + "-shm").exists()

    bad = tmp_path / "bad.db"
    bad.write_bytes(b"not a sqlite database")
    try:
        Catalog._replace_database(bad, dest)
    except ValueError:
        pass
    else:
        raise AssertionError("битый бэкап должен отклоняться")
    conn = sqlite3.connect(dest)
    try:
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "backup"
    finally:
        conn.close()


def test_proxy_task_creates_file_in_background(tmp_path):
    """Тяжёлое уменьшение фото не должно идти в GUI-потоке."""
    from app.views.photo_page import _ProxySignals, _ProxyTask
    from PIL import Image

    src = tmp_path / "big.jpg"
    Image.new("RGB", (2200, 1200), (40, 80, 120)).save(src, quality=85)
    proxy = tmp_path / "proxy.jpg"
    signals = _ProxySignals()
    seen: list[tuple] = []
    signals.ready.connect(lambda *args: seen.append(args))

    _ProxyTask(signals, str(src), str(proxy), 2200, 1200, 7).run()
    assert proxy.exists()
    assert seen and seen[0][3] == 7
    with Image.open(proxy) as im:
        assert max(im.size) <= 2048


def test_inline_viewer_strip_is_populated_without_blocking(tmp_path):
    """Группа дубликатов не декодируется целиком в GUI-потоке."""
    from app.views.duplicates import InlineViewer
    from PIL import Image

    paths = []
    for i in range(12):
        p = tmp_path / f"{i}.jpg"
        Image.new("RGB", (60, 40), (i * 10, 20, 30)).save(p)
        paths.append(str(p))
    viewer = InlineViewer()
    try:
        viewer.show_photos(paths, 0)
        assert viewer._strip is not None
        assert viewer._strip.count() == len(paths)
    finally:
        viewer.shutdown()


def test_settings_singleton_is_keyed_by_config_path(tmp_path, monkeypatch):
    """Один QSettings на путь: нет lost update между окном и диалогом."""
    from app import config

    a = tmp_path / "a.ini"
    b = tmp_path / "b.ini"
    monkeypatch.setenv("PHOTODESK_CONFIG", str(a))
    s1 = config.settings()
    s2 = config.settings()
    assert s1 is s2
    monkeypatch.setenv("PHOTODESK_CONFIG", str(b))
    s3 = config.settings()
    assert s3 is not s1


def test_stage_a_skips_video_embedding_and_per_file_hash_queries(tmp_path, monkeypatch):
    """Видео не должны дёргать cv2/PIL, а dHash — запрашиваться по файлу."""
    from app.duplicate_search import DuplicateSearchController
    from app.hashindex import format_dhash

    cat = Catalog(tmp_path / "c.db")
    folder = tmp_path / "ph"
    folder.mkdir()
    photo = folder / "a.jpg"
    video = folder / "v.mp4"
    photo.write_bytes(b"not really a jpeg")
    video.write_bytes(b"not really a video")
    cat.upsert_photos([
        {"path": str(photo), "folder": str(folder), "name": photo.name, "size": 1, "mtime": 1},
        {"path": str(video), "folder": str(folder), "name": video.name, "size": 1, "mtime": 1},
    ])
    # dHash у обоих уже есть — раньше для каждого файла всё равно был SELECT.
    cat.hash_cache_put_many([
        (str(photo), 1, 1, None, format_dhash(["a" * 16] * 4)),
        (str(video), 1, 1, None, format_dhash(["b" * 16] * 4)),
    ])

    def forbidden_hash_get(*_args, **_kwargs):
        raise AssertionError("hash_cache_get вызывается на каждый файл")

    monkeypatch.setattr(cat, "hash_cache_get", forbidden_hash_get)
    emb_calls: list[str] = []
    monkeypatch.setattr(
        "app.duplicates_semantic.compute_embedding",
        lambda p, reduced=False: emb_calls.append(p) or None,
    )
    monkeypatch.setattr("app.duplicates_semantic.compute_phash", lambda p: None)

    ctrl = DuplicateSearchController(cat, str(tmp_path / "thumbs"))
    rows = ctrl._load_or_compute_semantic(None)
    by_path = {r["path"]: r for r in rows}
    assert str(photo) in by_path and str(video) in by_path
    assert str(photo) in emb_calls
    assert str(video) not in emb_calls, "видео не должно читаться как изображение"
    assert by_path[str(video)]["embedding"] is None


def test_embedding_accepts_preloaded_image(tmp_path):
    """compute_embedding должен работать с уже декодированным кадром."""
    import cv2
    import numpy as np
    from app.semantic import compute_embedding
    from PIL import Image

    src = tmp_path / "img.jpg"
    # Однородная картинка отбрасывается как неинформативная — нужна текстура.
    im = Image.new("RGB", (320, 240))
    im.putdata([((x * 7) % 256, (y * 11) % 256, (x + y) % 256)
                for y in range(240) for x in range(320)])
    im.save(src)
    img = cv2.imread(str(src))
    assert img is not None
    a = compute_embedding(str(src))
    b = compute_embedding(str(src), img)
    assert a is not None and b is not None
    assert np.allclose(a, b)


def test_eta_formatting():
    from app.duplicate_search import _format_eta

    assert _format_eta(30) == "30 с"
    assert _format_eta(90) == "1 мин"
    assert _format_eta(3600) == "1 ч"
    assert _format_eta(5400) == "1 ч 30 мин"


def test_carousel_thumbnails_are_left_aligned():
    """Между кнопкой влево и первой миниатюрой не должно быть «дыры»."""
    from app.views.photo_page import ThumbStrip
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QIcon, QPixmap
    from PySide6.QtWidgets import QSpacerItem

    strip = ThumbStrip()
    strip.resize(600, 88)
    strip.show()
    app.processEvents()
    pm = QPixmap(80, 60)
    pm.fill(Qt.GlobalColor.blue)
    for i in range(9):
        strip.addPhoto(QIcon(pm), f"p{i}")
    app.processEvents()

    assert strip._buttons[0].x() == 0
    assert strip._scroll.horizontalScrollBar().value() == 0
    assert not any(
        isinstance(strip._row_l.itemAt(i), QSpacerItem)
        for i in range(strip._row_l.count())
    )


def test_carousel_nav_buttons_dim_at_edges(tmp_path):
    """На первой/последней фотографии соответствующая стрелка неактивна."""
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage

    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.setPhotos([
        {"path": str(tmp_path / f"{i}.jpg"), "name": f"{i}.jpg",
         "folder": str(tmp_path), "size": 1, "mtime": 1, "thumb": None}
        for i in range(3)
    ])
    page = PhotoPage(model)
    page._load(0)
    assert not page.prev_btn.isEnabled()
    assert page.next_btn.isEnabled()
    page._load(2)
    assert page.prev_btn.isEnabled()
    assert not page.next_btn.isEnabled()


def test_settings_dialog_alignment_and_dependent_fields(tmp_path, monkeypatch):
    """Вкладки Кэш/База данных: единая ось контролов и неактивные dependent-поля."""
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QCheckBox, QDialog, QSpinBox

    win = MainWindow(tmp_path / "data")
    captured: dict = {}

    def fake_exec(dialog):
        captured["dialog"] = dialog
        dialog.show()
        app.processEvents()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    try:
        win._open_settings()
        dlg = captured["dialog"]
        checks = {c.text(): c for c in dlg.findChildren(QCheckBox)}
        delay = dlg.findChild(QSpinBox, "scanDelaySpin")
        interval = dlg.findChild(QSpinBox, "scanIntervalSpin")
        days = dlg.findChild(QSpinBox, "autoOptDaysSpin")
        rebuild = dlg.findChild(QCheckBox, "hashRebuildNewCb")
        assert all(w is not None for w in (delay, interval, days, rebuild))

        checks["Сканировать при запуске"].setChecked(False)
        checks["Периодическое сканирование"].setChecked(False)
        checks["Автоматически оптимизировать базу каждые"].setChecked(True)
        checks["Фоновое хеширование"].setChecked(False)
        assert not delay.isEnabled()
        assert not interval.isEnabled()
        assert days.isEnabled()
        assert not rebuild.isEnabled()

        # Все числовые поля кэша стоят на одной вертикальной оси.
        names = ("cacheCountSpin", "cachePrefetchSpin", "thumbRamBudget",
                 "featuresSizeSpin", "videoPctSpin")
        spins = [dlg.findChild(QSpinBox, n) for n in names]
        assert all(s is not None for s in spins)
        xs = {s.mapToGlobal(s.rect().topLeft()).x() for s in spins}
        assert len(xs) == 1, f"поля стоят лесенкой: {xs}"
    finally:
        win.close()


def test_settings_choose_search_backend(tmp_path, monkeypatch):
    """Выбор ANN-алгоритма сохраняется в настройках."""
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QMessageBox, QSpinBox

    win = MainWindow(tmp_path / "data")
    captured: dict = {}
    # диалог сравнения путей данных в тесте не нужен (иначе модальный цикл)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: None)

    def fake_exec(dialog):
        captured["dialog"] = dialog
        dialog.show()
        app.processEvents()
        combo = dialog.findChild(QComboBox, "searchBackendCombo")
        space_combo = dialog.findChild(QComboBox, "embeddingSpaceCombo")
        ml_enabled = dialog.findChild(QCheckBox, "mlEnabledCb")
        spin = dialog.findChild(QSpinBox, "searchKnnSpin")
        assert combo is not None and space_combo is not None and spin is not None
        assert ml_enabled is not None
        assert space_combo.currentData() == "dinov2_small"
        assert "Task Queue" in ml_enabled.toolTip() or "Очереди задач" in ml_enabled.toolTip()
        idx = combo.findData("faiss")
        if idx >= 0:
            combo.setCurrentIndex(idx)
        spin.setValue(24)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    try:
        win._open_settings()
        assert str(win.settings.value("duplicates/search_backend")) == "faiss"
        assert int(win.settings.value("duplicates/knn_k")) == 24
    finally:
        win.close()


def test_carousel_arrows_are_visible_in_dark_theme(tmp_path):
    """Стандартные стрелки Qt чёрные и не видны на тёмной панели."""
    from app import theme
    from app.catalog import Catalog
    from app.models import PhotoListModel
    from app.views.photo_page import PhotoPage, _themed_arrow_icon

    before = dict(theme.current())
    try:
        theme.set_theme("dark")
        icon = _themed_arrow_icon(left=True)
        im = icon.pixmap(24, 24).toImage()
        painted = {
            im.pixelColor(x, y).name()
            for y in range(24)
            for x in range(24)
            if im.pixelColor(x, y).alpha() > 0
        }
        assert theme.color("text").name() in painted
        assert "#000000" not in painted

        page = PhotoPage(PhotoListModel(Catalog(tmp_path / "c.db")))
        assert not page.prev_btn.icon().isNull()
        assert not page.next_btn.icon().isNull()
    finally:
        theme._current = before


def test_task_queue_scrolls_instead_of_growing_above_window(tmp_path):
    """Много задач не должны вытеснять панель за верхнюю границу окна."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    win.resize(1000, 700)
    win.show()
    try:
        q = win._task_queue
        for i in range(20):
            q.add_task(f"t{i}", f"Задача {i}")
        app.processEvents()
        assert q._scroll.isVisible()
        assert q.height() <= win.height() // 2 + 80, q.height()
        rows = list(q._tasks.values())
        assert len(rows) == 20
    finally:
        win.close()


def test_duplicate_search_queue_reappears_after_return(tmp_path):
    """Возврат на главный экран и повторный поиск обязаны показать очередь."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    win.resize(1100, 720)
    win.show()
    try:
        win._open_duplicates()
        page = win._dup_page
        panel = win._task_queue
        # состояние после визита в просмотрщик: панель скрыта
        panel._viewer_active = True
        panel.hide()
        app.processEvents()
        assert not panel.isVisible()

        page._new_ctrl.phaseChanged.emit("Этап А: индексация")
        app.processEvents()
        assert panel.isVisible()
        assert "duplicates" in panel._tasks
        assert not panel._viewer_active
    finally:
        win.close()


def test_task_queue_width_restored_after_viewer(tmp_path):
    """После возврата из просмотра панель не должна остаться узкой."""
    from app.main_window import MainWindow
    from app.ui.task_queue import TaskPriority

    win = MainWindow(tmp_path / "data")
    win.resize(1100, 720)
    win.show()
    try:
        q = win._task_queue
        expected = max(420, int(win.width() * 0.38))
        q._expanded = False  # эмулируем stale-состояние свёрнутой панели
        win._position_task_queue()
        assert q.width() < expected

        q._expanded = True
        q.add_task("scan", "Сканирование", priority=TaskPriority.HIGH, pausable=True)
        q._viewer_active = True
        q.hide()
        win._back_to_library()
        app.processEvents()
        assert q.width() >= expected, f"панель осталась узкой: {q.width()}"
    finally:
        win.close()


def test_task_queue_percent_is_not_clipped(tmp_path):
    """Проценты не должны уходить за правый край панели при скроллбаре."""
    from app.main_window import MainWindow, TaskPriority

    win = MainWindow(tmp_path / "data")
    win.resize(1000, 700)
    win.show()
    try:
        q = win._task_queue
        for i in range(12):
            q.add_task(f"t{i}", f"Задача {i}", priority=TaskPriority.HIGH, pausable=True)
            q.update_task(f"t{i}", 1088, 36516, "Обработано: 1088 из 36516")
        app.processEvents()
        app.processEvents()  # отложенная подгонка под ширину вьюпорта
        viewport_w = q._scroll.viewport().width()
        assert q._container.width() == viewport_w
        for row in q._tasks.values():
            right = row.percent.x() + row.percent.width()
            assert right <= viewport_w, f"проценты обрезаны: {right} > {viewport_w}"
    finally:
        win.close()


def test_scanning_roots_helpers_are_thread_safe(tmp_path):
    """Фоновый _OpThread читает те же данные, что меняет GUI-поток."""
    from app.main_window import MainWindow

    win = MainWindow(tmp_path / "data")
    try:
        root = str(tmp_path / "ph")
        win._mark_scanning(root)
        assert win._is_scanning(root)
        assert root in win._scanning_roots_snapshot()
        win._unmark_scanning(root)
        assert not win._is_scanning(root)
    finally:
        win.close()


def test_low_priority_task_added_during_high_is_really_paused():
    """Раньше строка показывала «ожидание», но бэкенд продолжал работать."""
    from app.main_window import TaskPriority, _TaskQueuePanel

    q = _TaskQueuePanel()
    pauses: list[str] = []
    q.taskPauseRequested.connect(pauses.append)
    q.add_task("scan", "Скан", priority=TaskPriority.HIGH, pausable=True)
    pauses.clear()

    q.add_task("dup", "Дубликаты", priority=TaskPriority.NORMAL, pausable=True)
    assert q._tasks["dup"].is_paused()
    assert "dup" in pauses
    assert "dup" in q._auto_paused


def test_high_priority_arbiter_counts_tasks():
    """Завершение одной HIGH-задачи не должно размораживать остальные."""
    from app.main_window import TaskPriority, _TaskQueuePanel

    q = _TaskQueuePanel()
    q.add_task("dup", "Дубликаты", priority=TaskPriority.NORMAL, pausable=True)
    assert not q._tasks["dup"].is_paused()

    q.add_task("scan", "Скан", priority=TaskPriority.HIGH, pausable=True)
    q.add_task("hash", "Хеш", priority=TaskPriority.HIGH, pausable=True)
    assert q._currently_running_high_priority

    q.set_status("scan", "completed")
    assert q._currently_running_high_priority, "hash ещё работает"
    assert q._tasks["dup"].is_paused()

    q.set_status("hash", "completed")
    assert not q._currently_running_high_priority
    assert not q._tasks["dup"].is_paused()
    assert not q._auto_paused


def test_arbiter_does_not_resume_manually_paused_task():
    """Авто-возобновление не должно перезаписывать выбор пользователя."""
    from app.main_window import TaskPriority, _TaskQueuePanel

    q = _TaskQueuePanel()
    q.add_task("dup", "Дубликаты", priority=TaskPriority.NORMAL, pausable=True)
    q.add_task("scan", "Скан", priority=TaskPriority.HIGH, pausable=True)
    assert "dup" in q._auto_paused
    q.set_status("scan", "completed")
    assert not q._tasks["dup"].is_paused()

    # пользователь сам нажал «пауза»
    q._tasks["dup"].set_status("paused")
    q.add_task("hash", "Хеш", priority=TaskPriority.HIGH, pausable=True)
    assert "dup" not in q._auto_paused, "уже приостановленную вручную задачу не трогаем"
    q.set_status("hash", "completed")
    assert q._tasks["dup"].is_paused(), "задача не должна воскреснуть после HIGH"


def test_backup_service_stop_cancels_pending_first_backup(tmp_path):
    """Отложенный бэкап не должен стартовать после закрытия окна."""
    cat = Catalog(tmp_path / "c.db")
    svc = BackupService(cat, interval_ms=60_000)
    svc.start()
    assert svc._first_timer.isActive()
    svc.stop()
    assert not svc._first_timer.isActive()
    svc.backup_now()
    assert getattr(svc, "_thread", None) is None
