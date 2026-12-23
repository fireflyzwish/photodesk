"""Сворачивание PhotoDesk в системный трей.

Иконка создаётся лениво и только если среда поддерживает системный трей.
В безголовых сборках/тестах (offscreen Qt) `isSystemTrayAvailable()` возвращает
False, и приложение закрывается обычным образом без диалога.
"""

from __future__ import annotations

from PySide6.QtWidgets import QMenu, QMessageBox, QSystemTrayIcon

from app.i18n import t


def tray_available() -> bool:
    """True, если в текущей среде можно показать иконку в трее."""
    try:
        return bool(QSystemTrayIcon.isSystemTrayAvailable())
    except Exception:
        return False


def ask_close_action(parent=None) -> str | None:
    """Первый «крестик»: спросить «Свернуть в трей» или «Выйти».

    Возвращает 'tray' / 'quit' или None (пользователь отменил закрытие).
    Кнопки «Свернуть в трей» и «Выйти из программы» нейтральны по порядку:
    «Отмена» второй кнопкой не даёт случайно выйти.
    """
    box = QMessageBox(parent)
    box.setWindowTitle(t("close_action", "При закрытии окна"))
    box.setText(t("close_tray_prompt", "Что сделать с PhotoDesk?"))
    tray_btn = box.addButton(t("close_to_tray", "Свернуть в трей"), QMessageBox.ButtonRole.AcceptRole)
    quit_btn = box.addButton(t("close_quit", "Выйти из программы"), QMessageBox.ButtonRole.DestructiveRole)
    cancel_btn = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(tray_btn)
    box.exec()
    clicked = box.clickedButton()
    if clicked is tray_btn:
        return "tray"
    if clicked is quit_btn:
        return "quit"
    if clicked is cancel_btn:
        return None
    return None


class PhotoDeskTray(QSystemTrayIcon):
    """Иконка в трее: показать окно / выйти из программы."""

    def __init__(self, host, icon, parent=None):
        super().__init__(icon, parent)
        self._host = host
        self.activated.connect(self._on_activated)
        self.refresh_language()

    def refresh_language(self):
        """Пересоздать контекстное меню и подсказку после смены языка."""
        menu = QMenu()
        show_act = menu.addAction(t("tray_show", "Показать PhotoDesk"))
        show_act.triggered.connect(self.show_window)
        menu.addSeparator()
        quit_act = menu.addAction(t("tray_quit", "Выйти"))
        quit_act.triggered.connect(self._host._quit_app)
        self.setContextMenu(menu)
        self.setToolTip(t("tray_tooltip", "PhotoDesk"))

    def _on_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def show_window(self):
        self._host.showNormal()
        self._host.raise_()
        self._host.activateWindow()
