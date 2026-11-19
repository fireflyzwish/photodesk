"""Репозитории (mixin-ы) для Catalog."""

from .duplicate_cache import DuplicateCacheRepositoryMixin
from .folders import FolderRepositoryMixin
from .hashes import HashRepositoryMixin
from .photos import PhotoRepositoryMixin
from .roots import RootRepositoryMixin
from .semantic import SemanticRepositoryMixin
from .tags import TagRepositoryMixin

__all__ = [
    "DuplicateCacheRepositoryMixin",
    "FolderRepositoryMixin",
    "HashRepositoryMixin",
    "PhotoRepositoryMixin",
    "RootRepositoryMixin",
    "SemanticRepositoryMixin",
    "TagRepositoryMixin",
]