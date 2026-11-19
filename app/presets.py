"""Пресеты правок для пакетного применения (T2.8)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass
class Preset:
    name: str
    rotation: float = 0.0
    flip_h: bool = False
    flip_v: bool = False
    crop: tuple[float, float, float, float] | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Preset":
        return cls(
            name=data.get("name", "preset"),
            rotation=float(data.get("rotation", 0.0)),
            flip_h=bool(data.get("flip_h", False)),
            flip_v=bool(data.get("flip_v", False)),
            crop=tuple(data["crop"]) if data.get("crop") else None,
        )

    def save(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.name}.json"
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    @classmethod
    def load(cls, path: Path) -> "Preset":
        return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))

    @classmethod
    def list_presets(cls, directory: Path) -> list["Preset"]:
        if not directory.exists():
            return []
        out = []
        for p in directory.glob("*.json"):
            try:
                out.append(cls.load(p))
            except Exception:
                continue
        return out