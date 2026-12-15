#!/usr/bin/env python3
"""Миграция оставшихся пользовательских строк UI на i18n-каталоги.

Запуск в venv с установленным argostranslate:
    python tools/i18n_migrate_rest.py
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

from argostranslate.translate import translate

ROOT = Path(__file__).resolve().parents[1]
CATALOGS = ROOT / "app" / "translations"

FILES = [
    "app/coordinators_ui.py",
    "app/main_window.py",
    "app/views/duplicates.py",
    "app/views/photo_page.py",
    "app/views/folder_tree.py",
    "app/ui/task_queue.py",
    "app/ui/context_menus.py",
    "app/views/tags.py",
    "app/views/folder_manager.py",
]

# Только вызовы, где строковый аргумент гарантированно виден пользователю.
UI_CALLS = {
    "setText", "setToolTip", "setStatusTip", "setWindowTitle",
    "setPlaceholderText", "setTabText", "addAction", "setTitle",
    "QLabel", "QPushButton", "QCheckBox", "QRadioButton", "QAction",
    "QMessageBox", "QGroupBox", "QTabWidget",
}
MESSAGE_BOXES = {"about", "question", "warning", "information", "critical"}


def has_cyrillic(value: str) -> bool:
    return any("\u0400" <= c <= "\u04ff" for c in value)


def key_for(value: str) -> str:
    return "ui_" + hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]


def collect(path: Path, ru: dict[str, str]) -> list[tuple[int, int, int, int, str]]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    edits: list[tuple[int, int, int, int, str]] = []
    seen: set[tuple[int, int, int, int]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else ""
        )
        if name not in UI_CALLS and name not in MESSAGE_BOXES:
            continue
        for arg in node.args:
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                continue
            if not has_cyrillic(arg.value) or len(arg.value) < 3:
                continue
            if isinstance(parents.get(arg), ast.JoinedStr):
                continue
            span = (arg.lineno, arg.col_offset, arg.end_lineno, arg.end_col_offset)
            if span in seen:
                continue
            seen.add(span)
            key = key_for(arg.value)
            ru[key] = arg.value
            edits.append((*span, key))
    return sorted(edits, reverse=True)


def main() -> None:
    ru = json.loads((CATALOGS / "ru.json").read_text(encoding="utf-8"))
    en = json.loads((CATALOGS / "en.json").read_text(encoding="utf-8"))

    all_edits: dict[str, list[tuple[int, int, int, int, str]]] = {}
    fresh: dict[str, str] = {}
    for name in FILES:
        path = ROOT / name
        all_edits[name] = collect(path, fresh)

    print(f"Новых строк: {len(fresh)}")
    for key, value in fresh.items():
        ru[key] = value
        en[key] = translate(value, "ru", "en")

    for name, edits in all_edits.items():
        if not edits:
            continue
        path = ROOT / name
        lines = path.read_bytes().splitlines(keepends=True)
        for start_line, start_col, end_line, end_col, key in edits:
            value = ru[key]
            replacement = f"t({key!r}, {json.dumps(value, ensure_ascii=False)})".encode()
            if start_line == end_line:
                line = lines[start_line - 1]
                lines[start_line - 1] = line[:start_col] + replacement + line[end_col:]
            else:
                indent = lines[start_line - 1][:start_col]
                tail = lines[end_line - 1][end_col:]
                lines[start_line - 1:end_line] = [indent + replacement + tail]
        text = b"".join(lines).decode("utf-8")
        if "from app.i18n import t" not in text:
            # вставляем после блока from __future__ / первых импортов
            marker = "from PySide6"
            if marker in text:
                text = text.replace(marker, "from app.i18n import t\n" + marker, 1)
            else:
                raise RuntimeError(f"Нет точки вставки импорта: {name}")
        path.write_text(text, encoding="utf-8")
        print(f"{name}: {len(edits)}")

    (CATALOGS / "ru.json").write_text(
        json.dumps(ru, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (CATALOGS / "en.json").write_text(
        json.dumps(en, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
