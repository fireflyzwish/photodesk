"""Folder/photo rename and removal handlers for MainWindow."""

from __future__ import annotations

import logging
import os

from PySide6.QtWidgets import QMessageBox

from app.i18n import t
from app.paths import _is_under
from app.ui.context_menus import ContextMenuFactory, _safe_exec

logger = logging.getLogger(__name__)


class MainWindowFolderOpsMixin:
        def _on_folder_context_menu(self, pos, path: str):
            """Show context menu for folder in tree."""
            menu = ContextMenuFactory.create_folder_tree_menu(
                self,
                path,
                on_scan=lambda: self._scan_root(path, full=True),
                on_remove=lambda: self._remove_root(path),
                on_rename=lambda: self._rename_folder(path),
                on_delete=lambda: self._delete_folder(path),
            )
            _safe_exec(menu, pos)

        def _rename_photo(self, path: str):
            """Переименовать фото: файл + запись каталога, с откатом при ошибке БД."""
            if not path or not os.path.isfile(path):
                return
            from PySide6.QtWidgets import QInputDialog

            old = os.path.abspath(path)
            name, ok = QInputDialog.getText(
                self, "Переименовать фото", "Новое имя файла:", text=os.path.basename(old)
            )
            if not ok or not name.strip():
                return
            name = name.strip()
            if os.sep in name or (os.altsep and os.altsep in name):
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_fcd5df926f0e', "Имя не должно содержать разделитель пути."))
                return
            new = os.path.join(os.path.dirname(old), name)
            if new == old:
                return
            if os.path.exists(new):
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_14ad64f6837a', "Файл с таким именем уже существует."))
                return
            try:
                os.rename(old, new)
            except OSError as exc:
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось переименовать файл: {exc}")
                return
            try:
                self.catalog.move_photos([(old, new)])
            except Exception as exc:
                try:
                    os.rename(new, old)  # вернуть файл на место
                except OSError:
                    logger.warning("rename rollback failed: %s", new, exc_info=True)
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось обновить каталог: {exc}")
                return
            st = os.stat(new)
            self.catalog.upsert_photos([{
                "path": new,
                "folder": os.path.dirname(new),
                "name": name,
                "size": int(st.st_size),
                "mtime": int(st.st_mtime),
            }])
            self._refresh_current_view()
            self.statusBar().showMessage(f"Переименовано: {name}", 5000)

        def _rename_folder(self, path: str):
            """Переименовать папку: диск + все пути в каталоге."""
            if not path or not os.path.isdir(path):
                return
            from PySide6.QtWidgets import QInputDialog

            old = os.path.abspath(path)
            name, ok = QInputDialog.getText(
                self, "Переименовать папку", "Новое имя папки:", text=os.path.basename(old)
            )
            if not ok or not name.strip():
                return
            name = name.strip()
            if os.sep in name or (os.altsep and os.altsep in name):
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_fcd5df926f0e', "Имя не должно содержать разделитель пути."))
                return
            new = os.path.join(os.path.dirname(old), name)
            if new == old:
                return
            if os.path.exists(new):
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), t('ui_ff371fe74dc1', "Папка с таким именем уже существует."))
                return
            try:
                os.rename(old, new)
            except OSError as exc:
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось переименовать папку: {exc}")
                return
            try:
                self.catalog.rename_folder(old, new)
            except Exception as exc:
                try:
                    os.rename(new, old)
                except OSError:
                    logger.warning("folder rename rollback failed: %s", new, exc_info=True)
                QMessageBox.warning(self, t('ui_715e8f0c321e', "Переименовать"), f"Не удалось обновить каталог: {exc}")
                return
            if self._current_folder and _is_under(self._current_folder, old):
                self._current_folder = new + self._current_folder[len(old):]
            self._rebuild_tree()
            self._refresh_current_view()
            self.statusBar().showMessage(f"Папка переименована: {name}", 5000)

        def _delete_folder(self, path: str):
            """Удалить папку с содержимым в корзину и убрать её из каталога."""
            if not path or not os.path.isdir(path):
                return
            reply = QMessageBox.question(
                self, t('ui_c818ab41720f', "Удалить папку"),
                f"Удалить папку «{os.path.basename(path)}» и её содержимое в Корзину?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            from app.fsutil import move_to_recycle_bin

            succeeded, failed = move_to_recycle_bin([path])
            if not succeeded:
                QMessageBox.warning(self, t('ui_86ea33aef5e9', "Удалить"), t('ui_e0efe59b9d07', "Не удалось удалить папку."))
                return
            self.catalog.delete_root_content(path)
            self.catalog.remove_root(path)
            if self._current_folder and _is_under(self._current_folder, path):
                self._current_folder = None
            self._rebuild_tree()
            if self._current_folder:
                self._reload_current_folder()
            else:
                self._load_overview()
            msg = f"Удалено в Корзину: {os.path.basename(path)}"
            if failed:
                msg += f" (не удалось: {len(failed)})"
            self.statusBar().showMessage(msg, 8000)

        def _remove_root(self, path: str):
            """Remove a root folder from tracking."""
            reply = QMessageBox.question(
                self, t('ui_c818ab41720f', "Удалить папку"),
                f"Удалить папку '{os.path.basename(path)}' из отслеживаемых?\nФайлы на диске не будут затронуты.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.catalog.remove_root(path)
                self._rebuild_tree()
