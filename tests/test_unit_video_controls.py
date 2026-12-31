"""Регрессии панели видео и навигации после удаления видео."""

from __future__ import annotations

import os
import random
import time

import pytest
from app.models import PhotoListModel
from app.views.photo_page import PhotoPage
from app.views.video_player import RepeatMode
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QCheckBox


@pytest.fixture(scope="module", autouse=True)
def _qt_app():
    return QApplication.instance() or QApplication([])


class _FakePlayer:
    def __init__(self):
        self.calls: list[tuple] = []
        self.position = 0
        self._state = "stopped"
        self._status = None

    def play(self):
        self.calls.append(("play",))
        self._state = "playing"

    def pause(self):
        self.calls.append(("pause",))
        self._state = "paused"

    def stop(self):
        self.calls.append(("stop",))
        self._state = "stopped"
        self.position = 0

    def setPosition(self, value):
        self.calls.append(("seek", int(value)))
        self.position = int(value)

    def mediaStatus(self):
        return self._status

    def playbackState(self):
        if self._state == "playing":
            return QMediaPlayer.PlaybackState.PlayingState
        if self._state == "paused":
            return QMediaPlayer.PlaybackState.PausedState
        return QMediaPlayer.PlaybackState.StoppedState

    def duration(self):
        return 1000


class _FakeVideoPlayer:
    def __init__(self):
        self.loaded: list[str] = []
        self.stop_calls = 0
        self.volumes: list[int] = []
        self.muted: list[bool] = []

    def load(self, path: str):
        self.loaded.append(path)

    def stop(self, clear_source: bool = True):
        self.stop_calls += 1

    def stop_playback(self):
        self.stop_calls += 1

    def replay(self):
        pass

    def set_volume(self, value: int):
        self.volumes.append(int(value))

    def set_muted(self, muted: bool):
        self.muted.append(bool(muted))


def _video_model(tmp_path, count: int = 3):
    folder = tmp_path / "lib"
    folder.mkdir(parents=True, exist_ok=True)
    photos = []
    for i in range(count):
        p = folder / f"{i}.mp4"
        p.write_bytes(b"fake-video")
        photos.append({
            "path": str(p), "folder": str(folder), "name": p.name,
            "size": p.stat().st_size, "mtime": 1,
        })
    model = PhotoListModel(str(tmp_path / "thumbs"))
    model.setPhotos(photos)
    return model, photos


def _video_page(tmp_path, count: int = 3):
    model, photos = _video_model(tmp_path, count)
    page = PhotoPage(model)
    page.video_player = _FakeVideoPlayer()
    page.player = _FakePlayer()
    page.resize(900, 600)
    page.show()
    QApplication.instance().processEvents()
    return page, model, photos


def test_video_controls_use_icons_and_mode_buttons(tmp_path):
    page, _model, _photos = _video_page(tmp_path, 1)
    try:
        controls = page.video_controls
        assert not controls.findChildren(QCheckBox), "текстовый чекбокс автоповтора убран"

        for attr in (
            "play_pause_btn", "stop_btn", "repeat_one_btn",
            "repeat_all_btn", "shuffle_btn", "mute_btn",
            "video_prev_btn", "video_next_btn",
        ):
            btn = getattr(page, attr)
            assert btn.text() == "", f"{attr}: только иконка"
            assert not btn.icon().isNull(), f"{attr}: иконка должна быть"
            assert btn.toolTip(), f"{attr}: tooltip обязателен"
        assert page.play_btn is page.play_pause_btn
        assert page.pause_btn is page.play_pause_btn
        assert page.volume_slider.parent() is controls

        # Play/Pause — одна toggle-кнопка, иконка/подсказка меняются.
        play_icon = page.play_pause_btn.icon().cacheKey()
        play_tip = page.play_pause_btn.toolTip()
        page.play_pause_btn.click()
        assert page.play_pause_btn.isChecked()
        assert page.play_pause_btn.icon().cacheKey() != play_icon
        assert page.play_pause_btn.toolTip() != play_tip
        page.play_pause_btn.click()
        assert not page.play_pause_btn.isChecked()

        # Mute — toggle-кнопка с Volume/Mute; громкость сохраняется в слайдере.
        muted_icon = page.mute_btn.icon().cacheKey()
        muted_tip = page.mute_btn.toolTip()
        assert page.mute_btn.isChecked()
        page.mute_btn.click()
        assert not page.mute_btn.isChecked()
        assert page._video_muted is False
        assert page.mute_btn.icon().cacheKey() != muted_icon
        assert page.mute_btn.toolTip() != muted_tip
        page.volume_slider.setValue(35)
        assert page._video_volume == 35

        # Repeat One / Repeat All взаимоисключающие, Shuffle независимый.
        page.repeat_one_btn.click()
        assert page.repeat_mode == RepeatMode.One
        assert page.repeat_one_btn.isChecked()
        assert not page.repeat_all_btn.isChecked()
        page.repeat_all_btn.click()
        assert page.repeat_mode == RepeatMode.All
        assert page.repeat_all_btn.isChecked()
        assert not page.repeat_one_btn.isChecked()
        page.repeat_all_btn.click()
        assert page.repeat_mode == RepeatMode.Off
        page.shuffle_btn.click()
        assert page.shuffle_enabled is True
        assert page.shuffle_btn.isChecked()
        page.repeat_one_btn.click()
        assert page.repeat_mode == RepeatMode.One
        assert page.shuffle_enabled is True  # режимы развязаны
    finally:
        page.close()


def test_video_manual_nav_buttons_follow_shuffle(tmp_path):
    page, _model, photos = _video_page(tmp_path, 3)
    try:
        page.repeat_mode = RepeatMode.Off
        page.shuffle_enabled = True
        page.open(0)
        # Явная перемешанная очередь: следующий — 2, а не последовательный 1.
        page._shuffle_queue = [2, 1]
        page._shuffle_cycle_started = True
        page._shuffle_history = []
        page.video_next_btn.click()
        assert page._pos == 2
        # Назад — по истории перемешивания, возвращаемся на 0.
        page.video_prev_btn.click()
        assert page._pos == 0
        # История пуста — всё равно переход в случайный другой файл.
        page.video_prev_btn.click()
        assert page._pos in (1, 2)

        # Без shuffle кнопки ходят последовательно, как и раньше.
        page.shuffle_enabled = False
        page.open(0)
        page.video_next_btn.click()
        assert page._pos == 1
        page.video_prev_btn.click()
        assert page._pos == 0
    finally:
        page.close()


def test_video_repeat_modes_and_stop_behavior(tmp_path):
    page, _model, photos = _video_page(tmp_path, 3)
    try:
        paths = [p["path"] for p in photos]
        page.player = _FakePlayer()

        # Off: до конца списка и остановка на последнем.
        page.repeat_mode = RepeatMode.Off
        page.shuffle_enabled = False
        page.open(0)
        assert page._pos == 0 and page._current_path == paths[0]
        page._handle_end_of_media()
        assert page._pos == 1 and page._current_path == paths[1]
        page._handle_end_of_media()
        assert page._pos == 2 and page._current_path == paths[2]
        page._handle_end_of_media()
        assert page._pos == 2 and not page.play_pause_btn.isChecked()

        # RepeatAll: по кругу; ручные стрелки тоже замыкаются.
        page.repeat_mode = RepeatMode.All
        page._load(0)
        page._handle_end_of_media()
        page._handle_end_of_media()
        page._handle_end_of_media()
        assert page._pos == 0
        page.navigate(-1)
        assert page._pos == 2
        assert page.repeat_mode == RepeatMode.All
        page.navigate(1)
        assert page._pos == 0

        # RepeatOne: перезапуск текущего файла с 00:00, без перехода.
        page.repeat_mode = RepeatMode.One
        page._load(1)
        page.player.calls.clear()
        page.video_player.loaded.clear()
        page._handle_end_of_media()
        assert page._pos == 1 and page._current_path == paths[1]
        assert ("stop",) in page.player.calls
        assert ("seek", 0) in page.player.calls
        assert ("play",) in page.player.calls
        assert page.video_player.loaded == []

        # Стоп: остановка, позиция 00:00, без автоперехода.
        page.repeat_mode = RepeatMode.All
        page._load(1)
        page.player.calls.clear()
        page.stop_btn.click()
        assert ("stop",) in page.player.calls
        assert ("seek", 0) in page.player.calls
        assert page.seek_slider.value() == 0
        assert page.time_label.text().startswith("0:00")
        assert not page.play_pause_btn.isChecked()
        pos_before = page._pos
        calls_before = list(page.player.calls)
        page._handle_end_of_media()
        assert page._pos == pos_before
        assert page.player.calls == calls_before

        # Переход между видео сохраняет mute/volume и режим.
        page.repeat_mode = RepeatMode.All
        page.shuffle_enabled = True
        page.mute_btn.setChecked(False)
        page.volume_slider.setValue(27)
        page._load(0)
        page._load(1)
        assert page._video_muted is False
        assert page._video_volume == 27
        assert page.repeat_mode == RepeatMode.All
        assert page.shuffle_enabled is True
        assert page.video_player.muted[-1] is False
        assert page.video_player.volumes[-1] == 27
    finally:
        page.close()


def test_video_shuffle_and_single_file_edge_cases(tmp_path):
    random.seed(7)
    page, _model, _photos = _video_page(tmp_path, 3)
    try:
        # Shuffle + Off: каждый файл один раз, без повтора подряд, затем стоп.
        page.repeat_mode = RepeatMode.Off
        page.shuffle_enabled = True
        page.open(0)
        seen = [page._pos]
        for _ in range(3):
            page._handle_end_of_media()
            seen.append(page._pos)
        assert seen[0] == 0
        assert seen[1] != 0 and seen[2] != seen[1]
        assert set(seen[:3]) == {0, 1, 2}
        assert seen[3] == seen[2]  # очередь исчерпана — остановились
        assert not page.play_pause_btn.isChecked()

        # Shuffle + RepeatAll: новый цикл перемешивания, без повтора подряд.
        page.repeat_mode = RepeatMode.All
        page.shuffle_enabled = True
        page._load(0)
        seq = [page._pos]
        for _ in range(9):
            page._handle_end_of_media()
            seq.append(page._pos)
        assert all(0 <= pos < 3 for pos in seq)
        assert all(seq[i] != seq[i + 1] for i in range(len(seq) - 1))
        assert len(set(seq)) == 3
    finally:
        page.close()

    # Один файл: RepeatOne/RepeatAll/Shuffle не падают и не зацикливаются.
    single_page, _m, single_photos = _video_page(tmp_path / "one", 1)
    try:
        path = single_photos[0]["path"]
        for mode in (RepeatMode.One, RepeatMode.All):
            single_page.repeat_mode = mode
            single_page.shuffle_enabled = False
            single_page.open(0)
            single_page.player.calls.clear()
            single_page._handle_end_of_media()
            assert single_page._pos == 0
            assert single_page._current_path == path
            assert ("play",) in single_page.player.calls

        # Shuffle без круга на одном файле просто останавливается.
        single_page.repeat_mode = RepeatMode.Off
        single_page.shuffle_enabled = True
        single_page.open(0)
        single_page.player.calls.clear()
        single_page._handle_end_of_media()
        assert single_page._pos == 0
        assert not single_page.play_pause_btn.isChecked()
        assert ("play",) not in single_page.player.calls

        # Shuffle + RepeatAll на одном файле зацикливает его без RecursionError.
        single_page.repeat_mode = RepeatMode.All
        single_page.shuffle_enabled = True
        single_page.open(0)
        single_page.player.calls.clear()
        single_page._handle_end_of_media()
        assert single_page._pos == 0
        assert ("play",) in single_page.player.calls
    finally:
        single_page.close()


def test_delete_video_navigation_and_empty_state(tmp_path):
    page, model, photos = _video_page(tmp_path, 3)
    back: list[int] = []
    page.backRequested.connect(lambda: back.append(1))
    try:
        page.open(1)
        assert page._pos == 1 and page._current_path == photos[1]["path"]

        # Удаление из середины: открывается следующий (встал на индекс 1).
        page.note_paths_deleted([photos[1]["path"]])
        model.setPhotos([photos[0], photos[2]])
        assert page._pos == 1
        assert page._current_path == photos[2]["path"]
        assert page.name_label.text() == "2.mp4"
        assert page.path_label.text() == photos[2]["path"]
        assert page.strip.count() == 2
        assert page.strip._buttons[1].isChecked()

        # Удаление последнего: открывается предыдущий (Count - 1).
        page.note_paths_deleted([photos[2]["path"]])
        model.setPhotos([photos[0]])
        assert page._pos == 0
        assert page._current_path == photos[0]["path"]
        assert page.name_label.text() == "0.mp4"
        assert page.path_label.text() == photos[0]["path"]
        assert page.strip.count() == 1
        assert page.strip._buttons[0].isChecked()

        # Удаление единственного: пустое состояние без исключений, возврат в библиотеку.
        page.note_paths_deleted([photos[0]["path"]])
        model.setPhotos([])
        assert back == [1]
        assert page._pos == -1
        assert page._current_path is None
        assert page.name_label.text() == "—"
        assert page.path_label.text() == ""
        assert page.strip.count() == 0
        assert page.view._pixmap is None
        assert page.video_player.stop_calls >= 1
        assert not page.play_pause_btn.isChecked()
        assert page.seek_slider.value() == 0
    finally:
        page.close()


def test_delete_video_in_mainwindow_viewer_syncs_info(tmp_path, monkeypatch):
    from app.main_window import MainWindow
    from PySide6.QtWidgets import QMessageBox

    app = QApplication.instance() or QApplication([])
    win = MainWindow(tmp_path / "data")
    try:
        folder = tmp_path / "lib"
        folder.mkdir()
        paths: list[str] = []
        photos: list[dict] = []
        for i in range(3):
            p = folder / f"v{i}.mp4"
            p.write_bytes(b"fake-video")
            win.catalog.upsert_photos([{
                "path": str(p), "folder": str(folder), "name": p.name,
                "size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
            }])
            paths.append(str(p))
            photos.append({
                "path": str(p), "folder": str(folder), "name": p.name,
                "size": p.stat().st_size, "mtime": int(p.stat().st_mtime),
            })
        win._start_page_active = False
        win._user_navigated = True
        win._current_folder = str(folder)
        win._lib_ctrl.current_folder = str(folder)
        win.model.setPhotos(photos)
        win.photo_page.video_player = _FakeVideoPlayer()
        win.photo_page.player = _FakePlayer()
        win._open_photo(1)
        assert win.photo_page._pos == 1
        assert win.photo_page._current_path == paths[1]

        def fake_recycle(items):
            for item in items:
                os.remove(item)
            return list(items), []

        monkeypatch.setattr("app.main_window.move_to_recycle_bin", fake_recycle)
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        win._delete_paths([paths[1]])

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            if (
                win.model.photoCount() == 2
                and win.photo_page._current_path == paths[2]
            ):
                break
            time.sleep(0.01)
        assert win.pages.currentWidget() is win.photo_page
        assert win.model.photoCount() == 2
        page = win.photo_page
        assert page._pos == 1
        assert page._current_path == paths[2]
        assert page.name_label.text() == "v2.mp4"
        assert page.path_label.text() == paths[2]
        assert page.strip.count() == 2
    finally:
        win.close()
