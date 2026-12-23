"""Регрессии сворачивания в трей и настройки поведения при закрытии."""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main_window import MainWindow  # noqa: E402
from PySide6.QtCore import QEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QComboBox,
    QDialog,
    QMessageBox,
)


def test_close_action_combo_has_all_modes(monkeypatch, qapp, tmp_path):
    """В «Общие → Поведение» есть все три варианта закрытия."""
    from app.i18n import get_language, set_language

    prev = get_language()
    set_language("ru")
    win = MainWindow(tmp_path / "data")
    captured = {}

    def fake_exec(dialog):
        captured["dlg"] = dialog
        dialog.show()
        qapp.processEvents()
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(QDialog, "exec", fake_exec)
    try:
        win._open_settings()
        combo = captured["dlg"].findChild(QComboBox, "closeActionCombo")
        assert combo is not None
        assert [combo.itemData(i) for i in range(combo.count())] == [
            "ask", "tray", "quit",
        ]
        assert combo.currentData() == "ask"
    finally:
        win.close()
        set_language(prev)


def test_first_close_asks_and_choice_is_remembered(qapp, tmp_path, monkeypatch):
    import app.tray as tray_mod

    win = MainWindow(tmp_path / "data")
    monkeypatch.setattr(tray_mod, "tray_available", lambda: True)
    monkeypatch.setattr(win, "_ensure_tray", lambda: object())
    monkeypatch.setattr(win, "_minimize_to_tray", lambda: True)

    choices = iter(["tray"])
    monkeypatch.setattr(tray_mod, "ask_close_action", lambda parent=None: next(choices))
    win.show()
    ev = QEvent(QEvent.Type.Close)
    win.closeEvent(ev)
    assert not ev.isAccepted()
    assert win.settings.value("ui/close_action") == "tray"
    win._closing = True
    win.close()


def test_settings_tray_closes_without_prompt(qapp, tmp_path, monkeypatch):
    import app.tray as tray_mod

    win = MainWindow(tmp_path / "data")
    win.settings.setValue("ui/close_action", "tray")
    monkeypatch.setattr(tray_mod, "tray_available", lambda: True)
    monkeypatch.setattr(tray_mod, "ask_close_action", lambda *_a, **_k: 1 / 0)
    monkeypatch.setattr(win, "_minimize_to_tray", lambda: True)
    win.show()
    ev = QEvent(QEvent.Type.Close)
    win.closeEvent(ev)
    assert not ev.isAccepted()
    win._closing = True
    win.close()


def test_menu_exit_bypasses_tray(qapp, tmp_path, monkeypatch):
    import app.tray as tray_mod

    win = MainWindow(tmp_path / "data")
    monkeypatch.setattr(tray_mod, "tray_available", lambda: True)
    monkeypatch.setattr(tray_mod, "ask_close_action", lambda *_a, **_k: 1 / 0)
    win.show()
    win._quit_app()
    assert win._closing is True


def test_tray_menu_retranslates_on_language_change(qapp, tmp_path):
    from app.i18n import get_language, set_language
    from app.tray import PhotoDeskTray

    prev = get_language()
    win = MainWindow(tmp_path / "data")
    icon = qapp.style().standardIcon(
        __import__("PySide6.QtWidgets", fromlist=["QStyle"]).QStyle.StandardPixmap.SP_ComputerIcon
    )
    tray = PhotoDeskTray(win, icon)
    try:
        set_language("ru")
        tray.refresh_language()
        assert [a.text() for a in tray.contextMenu().actions() if a.text()] == [
            "Показать PhotoDesk", "Выйти",
        ]
        set_language("en")
        tray.refresh_language()
        assert [a.text() for a in tray.contextMenu().actions() if a.text()] == [
            "Show PhotoDesk", "Exit",
        ]
    finally:
        tray.hide()
        set_language(prev)
        win.close()
