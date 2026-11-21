"""Абстракция хранилища для облачной синхронизации (T4.8). Опционально."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path


class StorageBackend(ABC):
    @abstractmethod
    def upload(self, local_path: str, remote_key: str) -> bool: ...

    @abstractmethod
    def download(self, remote_key: str, local_path: str) -> bool: ...

    @abstractmethod
    def delete(self, remote_key: str) -> bool: ...

    @abstractmethod
    def list_keys(self, prefix: str = "") -> list[str]: ...


class LocalStorageBackend(StorageBackend):
    """Локальная реализация (копирование файлов)."""

    def __init__(self, root: str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        # pathlib: абсолютный key полностью переопределяет root, а «..»
        # выходит за него. Иначе upload/delete пишут и удаляют произвольные
        # файлы пользователя (правило §2.3 beam.md — данные неприкосновенны).
        if not key or Path(key).is_absolute():
            raise ValueError(f"invalid storage key: {key!r}")
        root = self.root.resolve()
        p = (root / key).resolve()
        if not p.is_relative_to(root):
            raise ValueError(f"storage key escapes root: {key!r}")
        return p

    @staticmethod
    def _atomic_copy(src: Path, dst: Path) -> None:
        """Копировать через временный файл рядом и atomарно подменить цель.

        Прямой copy2 по конечному пути оставлял обрезанный файл при сбое
        посреди копирования — данные либо терялись, либо выглядели валидными.
        """
        import shutil

        tmp = dst.with_name(f".{dst.name}.{os.getpid()}.part")
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)

    def upload(self, local_path: str, remote_key: str) -> bool:
        try:
            dst = self._path(remote_key)
            dst.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_copy(Path(local_path), dst)
            return True
        except Exception:
            return False

    def download(self, remote_key: str, local_path: str) -> bool:
        try:
            src = self._path(remote_key)
            target = Path(local_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_copy(src, target)
            return True
        except Exception:
            return False

    def delete(self, remote_key: str) -> bool:
        try:
            self._path(remote_key).unlink(missing_ok=True)
            return True
        except Exception:
            return False

    def list_keys(self, prefix: str = "") -> list[str]:
        out = []
        for p in self.root.rglob("*"):
            if p.is_file():
                rel = str(p.relative_to(self.root))
                if rel.startswith(prefix):
                    out.append(rel)
        return out