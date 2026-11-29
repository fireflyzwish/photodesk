"""Характеризационные тесты этапа 0 архитектурного рефакторинга.

Фиксируют НАБЛЮДАЕМОЕ поведение MainWindow до выноса кода в новые модули.
После каждого этапа рефакторинга этот файл должен проходить без изменений —
если тест падает, значит поведение случайно поменялось.
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.app_state import AppState  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

app = QApplication.instance() or QApplication([])


def test_mainwindow_composes_services(tmp_path):
    """Все подсистемы создаются и доступны как атрибуты окна."""
    win = MainWindow(tmp_path / "data")
    try:
        assert win.settings is not None
        assert win.catalog is not None
        assert win.model is not None
        assert isinstance(win.app_state, AppState)
        for name in (
            "_lib_ctrl", "_search_ctrl", "_scan_ctrl", "_hash_svc",
            "_backup_service", "_worker", "_task_queue", "photo_page", "grid",
        ):
            assert getattr(win, name, None) is not None, name
        assert win.stack.currentWidget() is win.empty
        assert win.pages.currentIndex() == 0
    finally:
        win.close()


def test_window_state_is_written_on_close(tmp_path):
    """closeEvent сохраняет геометрию, сплиттер и текущую папку в INI."""
    win = MainWindow(tmp_path / "data")
    folder = tmp_path / "photos"
    folder.mkdir()
    win._current_folder = str(folder)
    win.resize(1100, 720)
    try:
        win.close()
        assert win.settings.value("current_folder") == str(folder)
        assert win.settings.value("geometry") is not None
        assert win.settings.value("splitter") is not None
        assert win._closing is True
    finally:
        if not win._closing:
            win.close()


def test_current_folder_is_restored_on_startup(tmp_path):
    """Сохранённая папка поднимается при следующем запуске."""
    data = tmp_path / "data"
    folder = tmp_path / "photos"
    folder.mkdir()
    win = MainWindow(data)
    win._current_folder = str(folder)
    win.close()
    win2 = MainWindow(data)
    win2.settings.setValue("view/startup_page", "last_folder")
    try:
        # до _startup_load папка лежит в staging-поле, а не в _current_folder
        assert win2._restored_folder == str(folder)
        win2._startup_load()
        assert win2._current_folder == str(folder)
    finally:
        win2.close()


def test_duplicates_page_is_lazy_and_wired_to_task_queue(tmp_path):
    """Страница дубликатов создаётся по требованию и сразу подключена к очереди."""
    win = MainWindow(tmp_path / "data")
    try:
        assert win._dup_page is None
        win._open_duplicates()
        page = win._dup_page
        assert page is not None
        assert win.pages.indexOf(page) >= 0
        assert page._new_ctrl is not None
        # прогресс дубликатов должен попадать в общую очередь задач
        page._new_ctrl.phaseChanged.emit("Тест")
        page._new_ctrl.progressChanged.emit(3, 10, "≈1 мин · 3 файл/с")
        app.processEvents()
        assert win._task_queue._tasks.get("duplicates") is not None
    finally:
        win.close()


def test_window_title_contains_commit_tag(tmp_path):
    """По заголовку окна всегда видно запущенную версию кода."""
    from app.version import APP_TITLE, commit_tag

    win = MainWindow(tmp_path / "data")
    try:
        assert win.windowTitle() == APP_TITLE
        assert commit_tag() in win.windowTitle()
        assert win.windowTitle().startswith("PhotoDesk · ")
    finally:
        win.close()


def test_mainwindow_stays_within_size_budget():
    """Предохранитель этапа 5: MainWindow не должен снова стать монолитом."""
    root = Path(__file__).resolve().parent.parent
    lines = len((root / "app" / "main_window.py").read_text().splitlines())
    assert lines < 1500, f"MainWindow вырос до {lines} строк"


def test_qsettings_is_only_used_in_config_module():
    """Единая точка доступа к настройкам — app.config.settings()."""
    root = Path(__file__).resolve().parent.parent / "app"
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "config.py":
            continue
        if "QSettings(" in path.read_text():
            offenders.append(str(path.relative_to(root)))
    assert not offenders, offenders


def test_appstate_signals_are_the_state_contract(tmp_path):
    """AppState эмитит сигналы при изменении — контракт для этапа 2."""
    state = AppState()
    seen: list[str] = []
    state.currentFolderChanged.connect(seen.append)
    state.sortChanged.connect(lambda key, desc: seen.append(f"{key}:{desc}"))
    state.current_folder = "/tmp/a"
    state.set_sort("date", True)
    # повторная установка того же значения не должна эмитить
    state.current_folder = "/tmp/a"
    assert seen == ["/tmp/a", "date:True"]
