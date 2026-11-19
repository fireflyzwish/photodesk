"""Компонент воспроизведения видео для PhotoPage."""

from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QWidget


class VideoPlayer(QWidget):
    """Обёртка над QMediaPlayer + QVideoWidget.

    Инкапсулирует создание плеера и аудио-выхода; controls (seek, volume,
    mute, loop) остаются ответственностью страницы-владельца, но обращаются
    к публичным методам этого класса.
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
        self.player.setLoops(QMediaPlayer.Loops.Infinite)

    def load(self, path: str):
        self.player.stop()
        self.player.setSource(QUrl.fromLocalFile(path))
        self.player.play()

    def stop(self):
        self.player.stop()
        try:
            self.player.setSource(QUrl())
        except Exception:
            pass

    def set_volume(self, value: int):
        self.audio_output.setVolume(value / 100.0)

    def set_muted(self, muted: bool):
        self.audio_output.setMuted(muted)

    def set_loop(self, enabled: bool):
        self.player.setLoops(
            QMediaPlayer.Loops.Infinite if enabled else QMediaPlayer.Loops.Once
        )