"""Non-destructive edit graph: хранение правок в виде стека операций (JSON).

Оригинал файла никогда не перезаписывается: правки применяются к proxy
при предпросмотре и к полному разрешению при экспорте.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class EditOpType(StrEnum):
    CROP = "crop"
    ROTATE = "rotate"
    FLIP_H = "flip_h"
    FLIP_V = "flip_v"
    EXPOSURE = "exposure"
    CONTRAST = "contrast"
    SATURATION = "saturation"
    TEMPERATURE = "temperature"
    SHARPEN = "sharpen"
    VIGNETTE = "vignette"


@dataclass
class EditOp:
    type: str
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def to_dict(self) -> dict:
        return {"type": self.type, "params": self.params, "enabled": self.enabled}

    @classmethod
    def from_dict(cls, data: dict) -> EditOp:
        return cls(
            type=data.get("type", ""),
            params=dict(data.get("params") or {}),
            enabled=bool(data.get("enabled", True)),
        )


@dataclass
class EditGraph:
    """Граф/стек правок для одного фото."""
    version: int = 1
    ops: list[EditOp] = field(default_factory=list)
    # метаданные источника (путь к оригиналу не меняется)
    source_path: str = ""
    source_size: int = 0
    source_mtime: int = 0

    def push(self, op: EditOp) -> None:
        self.ops.append(op)

    def pop(self) -> EditOp | None:
        if not self.ops:
            return None
        return self.ops.pop()

    def clear(self) -> None:
        self.ops.clear()

    def enabled_ops(self) -> list[EditOp]:
        return [o for o in self.ops if o.enabled]

    def to_json(self) -> str:
        return json.dumps(
            {
                "version": self.version,
                "source_path": self.source_path,
                "source_size": self.source_size,
                "source_mtime": self.source_mtime,
                "ops": [o.to_dict() for o in self.ops],
            },
            ensure_ascii=False,
            indent=2,
        )

    @classmethod
    def from_json(cls, text: str) -> EditGraph:
        data = json.loads(text)
        g = cls(
            version=int(data.get("version", 1)),
            source_path=str(data.get("source_path", "")),
            source_size=int(data.get("source_size", 0)),
            source_mtime=int(data.get("source_mtime", 0)),
        )
        for o in data.get("ops", []) or []:
            g.ops.append(EditOp.from_dict(o))
        return g

    def save(self, path: str | Path) -> None:
        # Sidecar — единственное место, где живут правки пользователя.
        # Прямая запись по целевому пути при сбое оставляла бы битый JSON,
        # который load_or_create молча заменил бы новым графом (потеря правок).
        dest = Path(path)
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
        try:
            tmp.write_text(self.to_json(), encoding="utf-8")
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: str | Path) -> EditGraph:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))


def sidecar_path(photo_path: str | Path) -> Path:
    """Путь к sidecar-файлу правок рядом с оригиналом."""
    p = Path(photo_path)
    return p.with_suffix(p.suffix + ".photodesk.json")


def load_or_create(photo_path: str | Path) -> EditGraph:
    sp = sidecar_path(photo_path)
    if sp.exists():
        try:
            return EditGraph.load(sp)
        except Exception:
            # Битый sidecar — единственная копия правок пользователя. Не
            # перезаписываем его новым графом молча: сохраняем рядом и пишем
            # предупреждение, чтобы правки можно было восстановить вручную.
            broken = sp.with_name(f"{sp.name}.broken.{int(time.time())}")
            try:
                os.replace(sp, broken)
                logger.warning("битый sidecar правок сохранён как %s", broken)
            except OSError:
                logger.warning("не удалось сохранить битый sidecar %s", sp, exc_info=True)
    g = EditGraph(source_path=str(photo_path))
    try:
        st = Path(photo_path).stat()
        g.source_size = st.st_size
        g.source_mtime = int(st.st_mtime)
    except OSError:
        pass
    return g