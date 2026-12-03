"""Короткий идентификатор собранной версии для заголовка окна и лога."""

from __future__ import annotations

import logging
import subprocess
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

APP_VERSION = "0.9"
RELEASE_DATE = "2026-12-03"


def _git(*args: str) -> str:
    root = Path(__file__).resolve().parents[1]
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, text=True, timeout=2
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except Exception:
        logger.debug("не удалось получить git-информацию", exc_info=True)
    return ""


@lru_cache(maxsize=1)
def commit_tag() -> str:
    """Короткий git-хеш текущей версии или 'dev' в сборке без .git."""
    return _git("rev-parse", "--short", "HEAD") or "dev"


@lru_cache(maxsize=1)
def branch_name() -> str:
    name = _git("rev-parse", "--abbrev-ref", "HEAD")
    if not name or name == "HEAD":
        return "detached"
    return name


APP_TITLE = "PhotoDesk"


def about_text() -> str:
    """Текст диалога «Справка → О программе» (локализуется)."""
    from app.i18n import t

    default = (
        f"PhotoDesk {APP_VERSION}\nСборка: {{commit}}\nДата: {RELEASE_DATE}\n\n"
        "Менеджер фотографий с тегами, оценками, поиском дубликатов "
        "и редактированием."
    )
    return t("about_text", default).format(commit=commit_tag())
