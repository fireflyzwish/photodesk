"""Компонент воспроизведения видео для PhotoPage."""

from __future__ import annotations

from enum import StrEnum

from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QWidget


class RepeatMode(StrEnum):
    """Режим повтора после окончания текущего видео.

    ``Off`` — доиграть список до конца и остановиться;
    ``One`` — повторять текущий файл;
    ``All`` — повторять плейлист по кругу.
    Перемешивание хранится отдельным флагом ``shuffle_enabled``.
    """

    Off = "off"
    One = "one"
    All = "all"


class VideoPlayer(QWidget):
    """Обёртка над QMediaPlayer + QVideoWidget.

    Инкапсулирует создание плеера и аудио-выхода. Логика повторения и
    перемешивания живёт в ``PhotoPage``: плеер всегда играет один раз до
    ``EndOfMedia``, чтобы страница могла сама решить, что делать дальше.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.video_widget = QVideoWidget()
        self.player = QMediaPlayer(self)
        # плагин FFmpeg уже загружен — можно погасить сырые логи libav
        from app.ffmpeg_quiet import suppress_ffmpeg_logs

        suppress_ffmpeg_logs()
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.8)
        self.player.setAudioOutput(self.audio_output)
        self.player.setVideoOutput(self.video_widget)
        # Повтор управляется страницей через EndOfMedia (RepeatMode), а не
        # бесконечным циклом самого QMediaPlayer.
        self.player.setLoops(QMediaPlayer.Loops.Once)

    def load(self, path: str):
        self.player.stop()
        self.player.setLoops(QMediaPlayer.Loops.Once)
        self.player.setSource(QUrl.fromLocalFile(path))
        self.player.play()

    def play(self):
        self.player.play()

    def pause(self):
        self.player.pause()

    def stop(self, clear_source: bool = True):
        self.player.stop()
        if clear_source:
            try:
                self.player.setSource(QUrl())
            except Exception:
                pass

    def stop_playback(self):
        """Остановить воспроизведение, оставив источник для повторного Play."""
        self.player.stop()

    def replay(self):
        """Перезапустить текущий файл с начала."""
        self.player.stop()
        self.player.setPosition(0)
        self.player.play()

    def set_volume(self, value: int):
        self.audio_output.setVolume(max(0, min(100, int(value))) / 100.0)

    def set_muted(self, muted: bool):
        self.audio_output.setMuted(bool(muted))

    def set_loop(self, enabled: bool):
        """Совместимость со старым API; бесконечный цикл больше не нужен."""
        self.player.setLoops(
            QMediaPlayer.Loops.Infinite if enabled else QMediaPlayer.Loops.Once
        )
