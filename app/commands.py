"""Command pattern для Undo/Redo редактора фото (T2.3)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Command:
    """Базовая команда."""
    name: str = ""
    timestamp: float = field(default_factory=time.monotonic)
    coalesce_window: float = 0.3  # секунды

    def execute(self, state: dict) -> dict:
        return state

    def undo(self, state: dict) -> dict:
        return state

    def can_coalesce(self, other: Command) -> bool:
        return (type(self) is type(other)
                and (other.timestamp - self.timestamp) <= self.coalesce_window)


class RotateCommand(Command):
    name = "rotate"
    def __init__(self, delta: float):
        super().__init__()
        self.delta = delta

    def execute(self, state):
        state["rotation"] = (state.get("rotation", 0.0) + self.delta) % 360
        return state

    def undo(self, state):
        state["rotation"] = (state.get("rotation", 0.0) - self.delta) % 360
        return state


class FlipCommand(Command):
    name = "flip"
    def __init__(self, axis: str):  # 'h' or 'v'
        super().__init__()
        self.axis = axis

    def execute(self, state):
        if self.axis == "h":
            state["flip_h"] = not state.get("flip_h", False)
        else:
            state["flip_v"] = not state.get("flip_v", False)
        return state

    def undo(self, state):
        return self.execute(state)  # flip toggles


class CropCommand(Command):
    name = "crop"
    def __init__(self, rect):
        super().__init__()
        self.rect = rect
        self.prev_rect = None

    def execute(self, state):
        self.prev_rect = state.get("crop")
        state["crop"] = self.rect
        return state

    def undo(self, state):
        state["crop"] = self.prev_rect
        return state


class UndoStack:
    def __init__(self, max_size: int = 100):
        self._commands: list[Command] = []
        self._index: int = -1
        self._max = max_size
        self._state: dict = {"rotation": 0.0, "flip_h": False, "flip_v": False, "crop": None}

    @property
    def state(self) -> dict:
        return self._state

    def reset(self, state: dict):
        """Задать состояние целиком (например, при применении пресета)."""
        self._commands.clear()
        self._index = -1
        self._state = dict(state)

    def push(self, cmd: Command):
        # coalescing
        if self._index >= 0 and self._commands[self._index].can_coalesce(cmd):
            last = self._commands[self._index]
            # накапливаем дельту для поворота
            if isinstance(cmd, RotateCommand) and isinstance(last, RotateCommand):
                cmd.delta = last.delta + cmd.delta
            self._state = last.undo(self._state)
            self._state = cmd.execute(self._state)
            self._commands[self._index] = cmd
            cmd.timestamp = time.monotonic()
            return
        # обрезать redo-ветку
        self._commands = self._commands[:self._index + 1]
        self._state = cmd.execute(self._state)
        self._commands.append(cmd)
        self._index += 1
        if len(self._commands) > self._max:
            self._commands.pop(0)
            self._index -= 1

    def undo(self) -> bool:
        if self._index < 0:
            return False
        cmd = self._commands[self._index]
        self._state = cmd.undo(self._state)
        self._index -= 1
        return True

    def redo(self) -> bool:
        if self._index >= len(self._commands) - 1:
            return False
        self._index += 1
        cmd = self._commands[self._index]
        self._state = cmd.execute(self._state)
        return True

    def clear(self):
        self._commands.clear()
        self._index = -1
        self._state = {"rotation": 0.0, "flip_h": False, "flip_v": False, "crop": None}