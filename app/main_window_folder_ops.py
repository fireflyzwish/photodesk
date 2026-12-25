"""Folder/photo rename and removal handlers for MainWindow."""

from __future__ import annotations

import logging
import os
import shutil

from PySide6.QtWidgets import QMessageBox

from app.i18n import t
from app.paths import _is_under, _norm
from app.ui.context_menus import ContextMenuFactory, _safe_exec

logger = logging.getLogger(__name__)


class MainWindowFolderOpsMixin:
        def _context_folders(self, path: str) -> list[str]:
            """Все выделенные папки, если контекст вызван на одной из них."""
            selected = self.tree.selected_folder_paths()
            if selected and any(_norm(p) == _norm(path) for p in selected):
                return selected
            return [path]

        def _folder_photo_paths(self, folders: list[str]) -> list[str]:
            """Пути всех фото внутри выбранных папок (рекурсивно, без дублей)."""
            out: list[str] = []
            seen: set[str] = set()
            for folder in folders or []:
                if not folder:
                    continue
                for row in self.catalog.get_paths_in_scope(folder):
                    p = row.get("path") if isinstance(row, dict) else row
                    if p and p not in seen:
                        seen.add(p)
                        out.append(p)
            return out

        def _refresh_after_folder_change(self):
            """Обновить текущее представление (папка/поиск/тег/обзор)."""
            if getattr(self, "_current_folder", None):
                self._reload_current_folder()
            elif self._search_text.strip():
                self._on_search(self._search_text)
            elif self._current_tag or self._all_tags_view:
                self._on_tag_selected(self._current_tag)
            else:
                self._load_overview()

        def _open_tags_for_folders(self, folders: list[str] | None = None):
            """Назначить/снять теги сразу всем фото выбранных папок."""
            if folders is None:
                folders = self.tree.selected_folder_paths()
            paths = self._folder_photo_paths(list(folders))
            if not paths:
                self.statusBar().showMessage(
                    t("folder_no_photos", "В выбранных папках нет фото"), 5000
                )
                return
            if self._open_tags_dialog(paths):
                self._refresh_current_view()

        def _rate_folders(self, stars: int, folders: list[str] | None = None):
            """Массово поставить оценку всем фото выбранных папок."""
            if folders is None:
                folders = self.tree.selected_folder_paths()
            paths = self._folder_photo_paths(list(folders))
            if not paths:
                self.statusBar().showMessage(
                    t("folder_no_photos", "В выбранных папках нет фото"), 5000
                )
                return
            self.catalog.set_ratings(paths, int(stars))
            self._invalidate_search_cache()
            self.model.refresh_metadata(paths)
            if getattr(self.tree, "mode", "tree") == "rating":
                self._rebuild_tree()
            self._refresh_current_view()
            label = (
                t("prop_no_rating", "без оценки")
                if not stars
                else t("rating_of_10", "{stars} из 10").format(stars=stars)
            )
            self.statusBar().showMessage(
                t(
                    "folder_rating_status_fmt",
                    "Оценка для {count} фото: {label}",
                ).format(count=len(paths), label=label),
                6000,
            )

        def _move_folders(self, sources: list[str], target: str):
            """Переместить папки (с содержимым) внутрь target: диск + каталог."""
            if not sources or not target:
                return
            target = os.path.normpath(os.path.abspath(target))
            if not os.path.isdir(target):
                return
            valid: list[tuple[str, str]] = []
            conflicts: list[str] = []
            seen: set[str] = set()
            for raw in sources:
                if not raw:
                    continue
                src = os.path.normpath(os.path.abspath(raw))
                if src in seen:
                    continue
                seen.add(src)
                if not os.path.isdir(src):
                    continue
                if src == target or _is_under(target, src):
                    conflicts.append(os.path.basename(src))
                    continue
                if os.path.normpath(os.path.dirname(src)) == target:
                    continue  # уже в этой папке
                dest = os.path.join(target, os.path.basename(src))
                if os.path.exists(dest):
                    conflicts.append(os.path.basename(src))
                    continue
                valid.append((src, dest))
            if conflicts:
                QMessageBox.warning(
                    self,
                    t('ui_3c79fb960320', "Перемещение"),
                    t(
                        "folder_move_conflict_fmt",
                        "Не удалось переместить папки (уже существует или вложена): {names}",
                    ).format(names=", ".join(conflicts)),
                )
            if not valid:
                return

            physical: list[tuple[str, str]] = []
            failed = 0
            for src, dest in valid:
                try:
                    shutil.move(src, dest)
                except OSError:
                    logger.warning("folder move failed: %s -> %s", src, dest, exc_info=True)
                    failed += 1
                    continue
                physical.append((src, dest))
            if not physical:
                if failed:
                    QMessageBox.warning(
                        self,
                        t('ui_3c79fb960320', "Перемещение"),
                        t("folder_move_failed_fmt", "Не удалось переместить папок: {count}").format(
                            count=failed
                        ),
                    )
                return

            renamed: list[tuple[str, str]] = []
            try:
                for src, dest in physical:
                    self.catalog.rename_folder(src, dest)
                    renamed.append((src, dest))
            except Exception:
                logger.warning("rename_folder failed during move — rollback", exc_info=True)
                for src, dest in reversed(renamed):
                    try:
                        self.catalog.rename_folder(dest, src)
                    except Exception:
                        logger.warning("catalog folder rollback failed: %s", dest, exc_info=True)
                restored = 0
                for src, dest in reversed(physical):
                    try:
                        if os.path.exists(dest) and not os.path.exists(src):
                            shutil.move(dest, src)
                            restored += 1
                    except OSError:
                        logger.warning("folder move rollback failed: %s", dest, exc_info=True)
                QMessageBox.warning(
                    self,
                    t('ui_3c79fb960320', "Перемещение"),
                    t(
                        "folder_move_catalog_failed_fmt",
                        "Не удалось обновить каталог. Папки возвращены: {restored} из {total}.",
                    ).format(restored=restored, total=len(physical)),
                )
                self._rebuild_tree()
                return

            self._invalidate_search_cache()
            if getattr(self, "_current_folder", None):
                cur = os.path.normpath(os.path.abspath(self._current_folder))
                for src, dest in physical:
                    if _is_under(cur, src):
                        cur = dest + cur[len(src):]
                        self._current_folder = cur
                        break
            self._rebuild_tree()
            self._refresh_after_folder_change()
            msg = t(
                "folders_moved_status_fmt",
                "Перемещено папок: {count} → {folder}",
            ).format(count=len(physical), folder=os.path.basename(target) or target)
            if failed:
                msg += t("move_failed_count_fmt", ", не удалось: {count}").format(count=failed)
            self.statusBar().showMessage(msg, 8000)

        def _on_folder_context_menu(self, pos, path: str):
            """Show context menu for folder in tree."""
            folders = self._context_folders(path)
            menu = ContextMenuFactory.create_folder_tree_menu(
                self,
                path,
                on_scan=lambda: self._scan_root(path, full=True),
                on_remove=lambda: self._remove_root(path),
                on_rename=lambda: self._rename_folder(path),
                on_delete=lambda: self._delete_folder(path),
                on_tags=lambda: self._open_tags_for_folders(folders),
                on_rating=lambda stars: self._rate_folders(stars, folders),
            )
            _safe_exec(menu, pos)

        def _rename_photo(self, path: str):
            """Переименовать фото: файл + запись каталога, с откатом при ошибке БД."""
            if not path or not os.path.isfile(path):
                return
            from PySide6.QtWidgets import QInputDialog

            old = os.path.abspath(path)
            name, ok = QInputDialog.getText(
                self, t("rename_photo_title", "Переименовать фото"), t("new_file_name_label", "Новое имя файла:"), text=os.path.basename(old)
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
            self._invalidate_search_cache()
            page = getattr(self, "photo_page", None)
            current = getattr(page, "_current_path", None) if page is not None else None
            if current and os.path.normpath(current) == os.path.normpath(old):
                page.retarget_path(old, new)
            self._refresh_current_view()
            self.statusBar().showMessage(t("renamed_status_fmt", "Переименовано: {name}").format(name=name), 5000)

        def _rename_folder(self, path: str):
            """Переименовать папку: диск + все пути в каталоге."""
            if not path or not os.path.isdir(path):
                return
            from PySide6.QtWidgets import QInputDialog

            old = os.path.abspath(path)
            name, ok = QInputDialog.getText(
                self, t("rename_folder_title", "Переименовать папку"), t("new_folder_name_label", "Новое имя папки:"), text=os.path.basename(old)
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
            self._invalidate_search_cache()
            if self._current_folder and _is_under(self._current_folder, old):
                self._current_folder = new + self._current_folder[len(old):]
            self._rebuild_tree()
            self._refresh_current_view()
            self.statusBar().showMessage(t("folder_renamed_status_fmt", "Папка переименована: {name}").format(name=name), 5000)

        def _delete_folder(self, path: str):
            """Удалить папку с содержимым в корзину и убрать её из каталога."""
            if not path or not os.path.isdir(path):
                return
            reply = QMessageBox.question(
                self, t('ui_c818ab41720f', "Удалить папку"),
                t("delete_folder_question_fmt", "Удалить папку «{name}» и её содержимое в Корзину?").format(name=os.path.basename(path)),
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
            self._invalidate_search_cache()
            if self._current_folder and _is_under(self._current_folder, path):
                self._current_folder = None
            self._rebuild_tree()
            self._refresh_after_folder_change()
            msg = t("deleted_to_trash_fmt", "Удалено в Корзину: {name}").format(name=os.path.basename(path))
            if failed:
                msg += t("not_deleted_count_fmt", " (не удалось: {count})").format(count=len(failed))
            self.statusBar().showMessage(msg, 8000)

        def _remove_root(self, path: str):
            """Remove a root folder from tracking."""
            reply = QMessageBox.question(
                self, t('ui_c818ab41720f', "Удалить папку"),
                t("remove_root_question_fmt", "Удалить папку '{name}' из отслеживаемых?\nФайлы на диске не будут затронуты.").format(name=os.path.basename(path)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                # «Убрать из отслеживаемых» = убрать папку и её записи из базы
                # (файлы на диске не трогаем). Иначе фото оставались в ленте
                # до перезапуска, а при последнем корне — навсегда.
                removed_current = bool(
                    self._current_folder and _is_under(self._current_folder, path)
                )
                self.catalog.delete_root_content(path)
                self.catalog.remove_root(path)
                self._invalidate_search_cache()
                if removed_current:
                    self._current_folder = None
                self._rebuild_tree()
                self._refresh_after_folder_change()
