"""Общий базовый класс для миксинов MainWindow (только для mypy).

Миксины работают с атрибутамиMainWindow (`self.settings`, `self.catalog`, …),
которые появляются только после композиции в итоговом классе. Без этого
stub'а mypy выдавал бы сотни ложных `attr-defined` ошибок.
В рантайм класс пустой — поведение не меняется.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any


class MixinBase:
    if TYPE_CHECKING:

        def __getattr__(self, name: str) -> Any: ...
