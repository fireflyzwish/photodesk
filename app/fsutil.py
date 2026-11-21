import logging
import os
import stat
from pathlib import Path

from PySide6.QtCore import QCoreApplication

logger = logging.getLogger(__name__)


def _is_reparse_or_link(st) -> bool:
    """True для junction/симлинка — такую папку не удаляем."""
    attrs = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or (
        hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT")
        and bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def remove_empty_dirs(
    roots: list[str],
    cancel=None,
    progress=None,
) -> tuple[list[str], list[str]]:
    """Удалить пустые директории (без файлов и подпапок) под корнями.

    Обходится снизу вверх, поэтому цепочки «пустая папка внутри пустой»
    удаляются полностью. Сами корни не удаляются. Возвращает
    (удалённые пути, пути, которые удалить не удалось).

    ``cancel``/``progress`` — необязательные колбэки для фонового запуска:
    отмена проверяется на границе каждой папки, прогресс сообщается по корням.
    Старый вызов ``remove_empty_dirs(roots)`` работает как раньше.
    """
    removed: list[str] = []
    failed: list[str] = []
    for index, root in enumerate(roots):
        if cancel is not None and cancel():
            return removed, failed
        root_abs = os.path.abspath(root)
        if not os.path.isdir(root_abs):
            continue
        if progress is not None:
            progress(index + 1, len(roots), f"Корень: {root}")
        for dirpath, _dirnames, _filenames in os.walk(root_abs, topdown=False):
            if cancel is not None and cancel():
                return removed, failed
            if os.path.normcase(os.path.normpath(dirpath)) == os.path.normcase(
                root_abs
            ):
                continue  # сам корень не удаляем
            # dirnames/filenames — снимок на момент обхода: подпапки могли
            # уже удаляться в этом же проходе, поэтому проверяем актуальное
            # содержимое
            try:
                if os.listdir(dirpath):
                    continue
            except OSError:
                continue
            # не трогать junction/симлинки (не наши папки)
            try:
                st = os.lstat(dirpath)
            except OSError:
                continue
            if _is_reparse_or_link(st):
                continue
            try:
                os.rmdir(dirpath)
                removed.append(os.path.normpath(dirpath))
            except OSError:
                failed.append(os.path.normpath(dirpath))
    return removed, failed


def remove_empty_parents(
    paths: list[str], stop_roots: list[str]
) -> tuple[list[str], list[str]]:
    """Удалить опустевшие папки из ``paths`` и их пустых предков до корня.

    Для каждого пути: папка удаляется, только если действительно пуста;
    затем проверяется родитель — и так вверх, пока папка остаётся внутри
    одного из stop_roots. Сами корни не удаляются, пути вне корней не
    трогаются, junction/симлинки пропускается. Возвращает
    (удалённые пути, пути, которые удалить не удалось).

    В отличие от remove_empty_dirs не проходит все корни, а снимает только
    цепочки от указанных папок — для автоочистки после операций приложения.
    """
    roots = {os.path.normcase(os.path.abspath(r)) for r in stop_roots}
    removed: list[str] = []
    failed: list[str] = []

    def under_any_root(key: str) -> bool:
        for r in roots:
            sep = "/" if "/" in r and "\\" not in r else ("\\" if "\\" in r else "/")
            if key == r or key.startswith(r.rstrip("/\\") + sep):
                return True
        return False

    for path in paths:
        # сохраняем оригинальный регистр: пути уходят в catalog.drop_folders,
        # где удаление строк идёт по точному совпадению
        cur = os.path.abspath(os.path.normpath(path))
        while True:
            key = os.path.normcase(cur)
            if key in roots or not under_any_root(key):
                break  # дошли до корня (его не удаляем) или вне корней
            try:
                st = os.lstat(cur)
            except OSError:
                break  # папки уже нет — цепочка выше уже обработана
            if _is_reparse_or_link(st):
                break
            try:
                if os.listdir(cur):
                    break  # не пуста — дальше вверх не поднимаемся
            except OSError:
                break
            try:
                os.rmdir(cur)
            except OSError:
                failed.append(os.path.normpath(cur))
                break
            removed.append(os.path.normpath(cur))
            cur = os.path.dirname(cur)
    return removed, failed


def move_to_recycle_bin(paths: list[str]) -> tuple[list[str], list[str]]:
    """Move files to the system Recycle/Trash Bin (no permanent deletion).

    On Windows uses the Shell API; on Linux uses the FreeDesktop trash (gio).
    Returns (succeeded, failed) lists of paths.
    """
    paths = [p for p in paths if os.path.exists(p)]
    succeeded: list[str] = []
    failed: list[str] = []
    if not paths:
        return succeeded, failed

    if os.name != "nt":
        # Linux / FreeDesktop trash
        import shutil
        import subprocess

        trash_files = Path.home() / ".local" / "share" / "Trash" / "files"
        trash_info = Path.home() / ".local" / "share" / "Trash" / "info"
        try:
            trash_files.mkdir(parents=True, exist_ok=True)
            trash_info.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        # предпочитаем gio trash (корректные метаданные), иначе ручное перемещение
        gio = shutil.which("gio")
        if gio:
            # один процесс на пачку; при ошибке — поштучно, чтобы понять, какие не удались
            try:
                r = subprocess.run([gio, "trash", *paths], capture_output=True, text=True)
                batch_ok = r.returncode == 0
            except OSError:
                batch_ok = False
            if batch_ok:
                succeeded.extend(paths)
            else:
                for path in paths:
                    if not os.path.exists(path):
                        succeeded.append(path)  # пакетный вызов уже убрал файл
                        continue
                    try:
                        r = subprocess.run([gio, "trash", path], capture_output=True, text=True)
                        (succeeded if r.returncode == 0 else failed).append(path)
                    except OSError:
                        failed.append(path)
            QCoreApplication.processEvents()
            return succeeded, failed

        # ручной fallback в корзину FreeDesktop
        import time as _time
        import uuid
        from urllib.parse import quote

        for path in paths:
            try:
                src = Path(path)
                dest = trash_files / src.name
                if dest.exists():
                    # Секундный timestamp collisions приводил к перезаписи
                    # предыдущего файла с тем же именем os.rename() — данные
                    # терялись безвозвратно. UUID уникален для каждой операции.
                    dest = trash_files / f"{src.stem}_{uuid.uuid4().hex}{src.suffix}"
                shutil.move(str(src), str(dest))
                info = trash_info / (dest.name + ".trashinfo")
                # Path= в .trashinfo — URL-кодированный путь: '#', '%' и
                # переводы строк иначе ломают метаданные корзины.
                info.write_text(
                    "[Trash Info]\n"
                    f"Path={quote(str(src.resolve()))}\n"
                    f"DeletionDate={_time.strftime('%Y-%m-%dT%H:%M:%S')}\n",
                    encoding="utf-8",
                )
                succeeded.append(path)
            except OSError:
                failed.append(path)
        QCoreApplication.processEvents()
        return succeeded, failed

    # SHFILEOPSTRUCTW is a sequence of: hwnd, wFunc, pFrom, pTo, fFlags,
    # fAnyOperationsAborted, hNameMappings, progressTitle.
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", ctypes.c_uint),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("progressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 3
    # FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI
    FOF_FLAGS = 0x0004 | 0x0010 | 0x0040 | 0x0400

    shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]

    for path in paths:
        one = os.path.abspath(path) + "\0\0"
        op = SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=FO_DELETE,
            pFrom=one,
            pTo=None,
            fFlags=FOF_FLAGS,
            fAnyOperationsAborted=False,
            hNameMappings=None,
            progressTitle=None,
        )
        rc = shell32.SHFileOperationW(ctypes.byref(op))
        if rc == 0 and not op.fAnyOperationsAborted:
            succeeded.append(path)
        else:
            failed.append(path)

    QCoreApplication.processEvents()
    return succeeded, failed


def folder_date(path: str) -> int:
    """Дата папки для сортировки «по дате» (unix-время, 0 — неизвестно).

    Дата создания там, где её отдаёт ОС (Windows, macOS, BSD). На Linux
    st_ctime — время смены inode, а не создания, поэтому берём время
    последнего изменения состава папки.
    """
    try:
        st = os.stat(path)
    except OSError:
        return 0
    birth = getattr(st, "st_birthtime", None)
    return int(birth if birth else st.st_mtime)
