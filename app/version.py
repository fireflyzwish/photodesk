"""Короткий идентификатор собранной версии для заголовка окна и лога."""

from __future__ import annotations

import logging
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

APP_VERSION = "0.10"
RELEASE_DATE = "2026-12-23"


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


def _build_meta() -> dict[str, str]:
    """Метаданные сборки (сгенерированы tools/build_appimage.sh)."""
    try:
        from app import build_info

        return {
            "commit": str(getattr(build_info, "COMMIT", "")),
            "date": str(getattr(build_info, "DATE", "")),
        }
    except Exception:
        return {}


@lru_cache(maxsize=1)
def commit_tag() -> str:
    """Короткий git-хеш текущей версии или хеш сборки без .git."""
    return _git("rev-parse", "--short", "HEAD") or _build_meta().get("commit") or "dev"


@lru_cache(maxsize=1)
def branch_name() -> str:
    name = _git("rev-parse", "--abbrev-ref", "HEAD")
    if not name or name == "HEAD":
        return "detached"
    return name


APP_TITLE = "PhotoDesk"


@lru_cache(maxsize=1)
def _changelog_path() -> Path:
    # В исходниках CHANGELOG.md лежит в корне репозитория; в сборке он
    # копируется рядом с исполняемым файлом (см. PhotoDesk.spec).
    root = Path(__file__).resolve().parents[1]
    candidates = (root / "CHANGELOG.md", Path(sys.executable).parent / "CHANGELOG.md")
    return next((p for p in candidates if p.is_file()), Path())


def recent_changes(max_items: int = 5) -> list[str]:
    """Несколько последних пунктов раздела Unreleased из CHANGELOG.md.

    Читается при каждом открытии диалога: после обновления CHANGELOG
    «О программе» показывает свежий список без правки кода. Возвращает
    пустой список, если файл недоступен (например, в урезанной сборке).
    """
    path = _changelog_path()
    if not path:
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        logger.debug("не удалось прочитать CHANGELOG.md", exc_info=True)
        return []

    section: list[str] = []
    in_unreleased = False
    for line in text.splitlines():
        if line.startswith("## "):
            if in_unreleased:
                break
            in_unreleased = line.strip().lower() == "## unreleased"
            continue
        if not in_unreleased or not line.startswith("- "):
            continue
        item = line[2:].strip().replace("**", "")
        if item:
            section.append(item)
        if len(section) >= max_items:
            break
    return section


@lru_cache(maxsize=1)
def commit_date() -> str:
    """Дата последнего коммита (YYYY-MM-DD) или RELEASE_DATE в сборке без .git.

    В «О программе» должна быть актуальная дата сборки, а не зашитая в
    переводе: иначе после каждого коммита строка «Дата:» врала.
    """
    return _git("log", "-1", "--format=%cs") or _build_meta().get("date") or RELEASE_DATE


def release_date() -> str:
    """Дата для строки «Дата:» в формате DD.MM.YYYY (как в интерфейсе)."""
    raw = commit_date()
    try:
        year, month, day = raw.split("-")
        return f"{day}.{month}.{year}"
    except ValueError:
        return raw


def about_text() -> str:
    """Текст диалога «Справка → О программе» (локализуется)."""
    from app.i18n import t

    default = (
        f"PhotoDesk {APP_VERSION}\nСборка: {{commit}}\nДата: {{date}}\n\n"
        "Менеджер фотографий с тегами, оценками, поиском дубликатов "
        "и редактированием."
    )
    # Дата — отдельная подстановка {date}, а не зашитый текст в каталогах:
    # иначе после каждого коммита «О программе» показывало старую дату.
    base = t("about_text", default).format(commit=commit_tag(), date=release_date())
    changes = recent_changes()
    if not changes:
        return base
    lines = [base, "", t("about_recent", "Последние изменения:")]
    lines.extend(f"• {item}" for item in changes)
    lines.append(t("about_full_log", "Полный список: CHANGELOG.md"))
    return "\n".join(lines)
