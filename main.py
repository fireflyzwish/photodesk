import logging
import os
import sys
import threading
from pathlib import Path

from app.config import settings

logger = logging.getLogger("photodesk.unhandled")


def _install_exception_logging():
    """Писать необработанные исключения (в т.ч. OverflowError из Qt) в лог.

    Без этого shiboken-переполнения и падения фоновых потоков видны только
    в консоли, а пользовательский photodesk.log остаётся пустым.
    """
    def hook(exc_type, exc, tb):
        if issubclass(exc_type, OverflowError):
            # пишем только в лог: не дублируем и без того шумный вывод
            # libshiboken в консоль
            logger.warning("Переполнение int32 в Qt-вызове: %s", exc,
                           exc_info=(exc_type, exc, tb))
            return
        logger.error("Необработанное исключение", exc_info=(exc_type, exc, tb))
        sys.__excepthook__(exc_type, exc, tb)

    def thread_hook(args):
        name = args.thread.name if args.thread else "?"
        if issubclass(args.exc_type, OverflowError):
            logger.warning("Переполнение int32 в потоке %s: %s", name,
                           args.exc_value,
                           exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
            return
        logger.error("Необработанное исключение в потоке %s", name,
                     exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = thread_hook

# На некоторых Wayland-сессиях (особенно под XWayland) окно не появляется;
# принудительно используем XCB-платформу, которая стабильно показывает окно.
os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
# Qt принимает ОДНО имя устройства; список через «;» вызывает предупреждение
# «Unknown hw device type». По умолчанию не включаем, чтобы не ломать запуск
# на машинах без поддерживаемого декодера; явный выбор — через env.
_hw_decode = os.environ.get("PHOTODESK_HW_DECODE")
if _hw_decode:
    os.environ.setdefault("QT_FFMPEG_DECODING_HW_DEVICE_TYPES", _hw_decode.strip())

from app.i18n import set_language
from app.main_window import MainWindow
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme, setThemeColor

settings_lang = os.environ.get("PHOTODESK_LANG")
if not settings_lang:
    try:
        settings_lang = settings().value("ui/language", "ru")
    except Exception:
        settings_lang = "ru"
set_language(str(settings_lang))


def data_dir() -> Path:
    base = os.environ.get("PHOTODESK_HOME")
    if not base:
        s = settings()
        base = s.value("data_dir", "")
    p = Path(base) if base else Path.home() / ".photodesk"
    (p / "thumbs").mkdir(parents=True, exist_ok=True)
    return p


def make_app_icon() -> QPixmap:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    grad = QLinearGradient(0, 0, 64, 64)
    grad.setColorAt(0.0, QColor("#4cc2ff"))
    grad.setColorAt(1.0, QColor("#0067c0"))
    p.setBrush(grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 16, 16)
    p.setPen(QColor("white"))
    f = QFont()
    f.setBold(True)
    f.setPixelSize(30)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "P")
    p.end()
    return pm


def main():
    _install_exception_logging()
    # В Qt 6 масштабирование включено по умолчанию; старые AA_* атрибуты
    # ничего не делают и только создают иллюзию настройки (T3.8).
    app = QApplication(sys.argv)
    # OpenCV/Qt несут по копии FFmpeg: гасим сырые stderr-логи libav,
    # чтобы битые/недокачанные видео не засыпали консоль.
    from app.ffmpeg_quiet import suppress_ffmpeg_logs

    suppress_ffmpeg_logs()
    app.setApplicationName("PhotoDesk")
    app.setOrganizationName("PhotoDesk")
    setTheme(Theme.DARK)
    setThemeColor("#4cc2ff")
    app.setWindowIcon(make_app_icon())
    win = MainWindow(data_dir())
    win.show()
    app.processEvents()
    # защита от повреждённой геометрии в настройках (окно 10x10 и т.п.)
    if win.width() < 400 or win.height() < 300:
        win.resize(1280, 800)
        win.move(100, 100)
    win.raise_()
    win.activateWindow()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
