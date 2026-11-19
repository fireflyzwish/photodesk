"""Unit-тесты UndoStack (T2.3)."""

from app.commands import FlipCommand, RotateCommand, UndoStack


def test_undo_redo_rotate():
    s = UndoStack()
    s.push(RotateCommand(90))
    assert s.state["rotation"] == 90
    assert s.undo() is True
    assert s.state["rotation"] == 0
    assert s.redo() is True
    assert s.state["rotation"] == 90


def test_coalesce_rotate():
    s = UndoStack()
    c1 = RotateCommand(10)
    c1.timestamp = 0.0
    s.push(c1)
    c2 = RotateCommand(5)
    c2.timestamp = 0.1
    s.push(c2)
    # coalesced: одна команда
    assert len(s._commands) == 1
    assert s.state["rotation"] == 15


def test_flip_toggle():
    s = UndoStack()
    s.push(FlipCommand("h"))
    assert s.state["flip_h"] is True
    s.undo()
    assert s.state["flip_h"] is False