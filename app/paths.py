"""Общие функции канонизации и сравнения путей.

Вынесены из ``app.catalog`` и ``app.views.folder_tree``, где раньше
дублировались. Единая точка для всех модулей, чтобы не было расхождений
в обработке разделителей/регистра.
"""

import os


def _norm(path: str) -> str:
    """Canonical path form for storage/comparison.

    На всех платформах сводит обратные слэши к прямым до ``os.path.normpath``,
    чтобы смешанные пути (QFileDialog, старая БД, Windows-пути) канонизировались
    одинаково.
    """
    if not path:
        return path
    return os.path.normpath(str(path).replace("\\", "/"))


def _is_under(path: str, root: str) -> bool:
    """True if path == root or path is a descendant of root.

    Регистр учитывается только на Windows: на Linux «IMG» и «img» — разные папки.
    """
    p = _norm(path)
    r = _norm(root)
    if os.name == "nt":
        p = p.lower()
        r = r.lower()
    if p == r:
        return True
    sep = "/" if "/" in r and "\\" not in r else ("\\" if "\\" in r else "/")
    return p.startswith(r.rstrip("/\\") + sep)


def _like_prefix(path: str) -> str:
    r"""LIKE pattern matching a folder and everything under it.

    Uses ``!`` as the LIKE escape character. See ``app.catalog._like_prefix``
    for details.
    """
    lit = _norm(path).replace("!", "!!").replace("%", "!%").replace("_", "!_")
    sep = "/" if "/" in _norm(path) and "\\" not in _norm(path) else ("\\" if "\\" in _norm(path) else "/")
    return lit + sep + "%"


# Публичные алиасы без подчёркивания — для новых модулей.
norm = _norm
is_under = _is_under
like_prefix = _like_prefix