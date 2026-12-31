"""Обслуживание БД, кэша и фоновых работ меню.

Вынесено из ``MainWindow`` на этапе 3 архитектурного рефакторинга.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
)
from qfluentwidgets import PushButton

from app import theme
from app.config import as_bool, as_int
from app.i18n import t
from app.mixins_base import MixinBase

logger = logging.getLogger(__name__)


class _MenuJobThread(QThread):
    """Фоновая работа для пунктов меню, не имеющих своего прогресс-диалога."""

    jobDone = Signal(str, object)   # job_id, результат
    jobFailed = Signal(str)

    def __init__(self, job_id: str, fn, args: tuple, parent=None):
        super().__init__(parent)
        self.job_id = job_id
        self._fn = fn
        self._args = args

    def run(self):
        try:
            result = self._fn(*self._args)
        except Exception as exc:
            logger.warning("menu job %s failed", self.job_id, exc_info=True)
            self.jobFailed.emit(str(exc))
        else:
            self.jobDone.emit(self.job_id, result)
class CleanupReportDialog(QDialog):
    """Итог «Удаление пустых директорий»: что удалено, что не удалось."""

    def __init__(self, removed: list[str], failed: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(t("cleanup_title", "Удаление пустых директорий"))
        self.resize(560, 440)
        self._removed = list(removed)
        self._failed = list(failed)
        layout = QVBoxLayout(self)
        parts = []
        if self._removed:
            parts.append(t("cleanup_removed", "Удалено пустых папок: {}").format(len(self._removed)))
        else:
            parts.append(t("cleanup_none", "Пустых папок не найдено"))
        if self._failed:
            parts.append(t("cleanup_failed", "Не удалось удалить: {}").format(len(self._failed)))
        self._summary_lbl = QLabel("  ".join(parts))
        layout.addWidget(self._summary_lbl)
        list_w = QListWidget()
        for p in self._removed:
            list_w.addItem(QListWidgetItem(p))
        for p in self._failed:
            list_w.addItem(QListWidgetItem(f"⚠ {p}"))
        layout.addWidget(list_w, 1)
        close_btn = PushButton(t("close", "Закрыть"))
        close_btn.clicked.connect(self.accept)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(close_btn)
        layout.addLayout(row)



class MaintenanceMixin(MixinBase):
    def _optimize_database(self):
        """Тот же фоновый путь, что и кнопка в Настройках: без модального диалога."""
        self._run_with_progress("optimize", None, "Оптимизация базы данных")
    def _maybe_auto_optimize(self):
        """Запустить автооптимизацию, если включена и срок (db/auto_optimize_days) прошёл."""
        if getattr(self, "_closing", False):
            return
        s = self.settings
        if not as_bool(s.value("db/auto_optimize", False), False):
            return
        days = max(1, as_int(s.value("db/auto_optimize_days", 7), 7))
        last = as_int(s.value("db/last_optimize", 0), 0)
        if last and time.time() - last < days * 86400:
            return
        running = getattr(self, "_op_thread", None)
        if running is not None and running.isRunning():
            return
        self._run_with_progress("optimize", None, t("auto_optimization_title", "Автооптимизация базы данных"))
    def _compress_old_thumbs(self):
        from app.imaging import compress_old_thumbs
        self.statusBar().showMessage(t("compressing_thumbs", "Сжатие старых миниатюр…"), 5000)
        self._start_menu_job("compress_thumbs", compress_old_thumbs, self.thumbs_dir, 30)
    def _cleanup_empty_dirs(self):
        # collect roots
        roots = self.catalog.list_roots()
        if not roots:
            QMessageBox.information(self, t("no_roots_title", "Нет корней"), t("no_roots_hint", "Сначала добавьте папки через «Менеджер папок…»"))
            return
        reply = QMessageBox.question(
            self,
            t("cleanup_title", "Удаление пустых директорий"),
            t("cleanup_question", "Удалить пустые папки во всех отслеживаемых папках?\nФайлы не затрагиваются."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        root_paths = [r["path"] for r in roots]
        # поиск пустых папок может идти по тысячам каталогов — в фоне
        self._run_with_progress("cleanup_empty", root_paths, t("cleanup_search_title", "Поиск пустых директорий"))
    def _on_cleanup_finished(self, removed: list[str], failed: list[str], show_report: bool = True):
        if removed:
            try:
                self.catalog.drop_folders(removed)
            except Exception:
                logger.debug("drop_folders failed after cleanup", exc_info=True)
            self._invalidate_search_cache()
            self._rebuild_tree()
            self.statusBar().showMessage(
                t("cleanup_removed_status_fmt", "Удалено пустых папок: {count}").format(count=len(removed)), 8000
            )
        if show_report:
            CleanupReportDialog(removed, failed, self).exec()
    def _start_menu_job(self, job_id: str, fn, *args):
        """Запустить тяжёлую работу из меню вне UI-потока."""
        if any(t.job_id == job_id and t.isRunning() for t in self._menu_jobs):
            return
        thread = _MenuJobThread(job_id, fn, args, self)
        thread.jobDone.connect(self._on_menu_job_done)
        thread.jobFailed.connect(self._on_menu_job_failed)
        thread.finished.connect(lambda t=thread: self._menu_jobs.remove(t) if t in self._menu_jobs else None)
        self._menu_jobs.append(thread)
        thread.start()
    def _on_menu_job_done(self, job_id: str, result):
        if self._closing:
            return
        if job_id == "compress_thumbs":
            self.statusBar().showMessage(t("compressed_thumbs_status_fmt", "Сжато миниатюр: {count}").format(count=result), 5000)
    def _on_menu_job_failed(self, message: str):
        if not self._closing:
            QMessageBox.warning(self, t("operation_title", "Операция"), t("operation_failed_fmt", "Не удалось выполнить: {error}").format(error=message))  # type: ignore[arg-type]
    def _validate_data_dir(self, text: str):
        """Validate the data directory path."""
        path = Path(text.strip()) if text.strip() else None
        valid = True
        error_msg = ""
        if path:
            if not path.exists():
                valid = False
                error_msg = t("data_dir_missing", "Папка не существует")
            elif not path.is_dir():
                valid = False
                error_msg = t("data_dir_not_dir", "Указанный путь не является папкой")
            elif not os.access(path, os.W_OK):
                valid = False
                error_msg = t("data_dir_no_write", "Нет прав на запись в эту папку")
        else:
            valid = False
            error_msg = t("data_dir_empty", "Путь не может быть пустым")

        # Visual feedback
        if valid:
            self._data_dir_edit.setStyleSheet("")
            self._data_dir_edit.setToolTip(t("data_dir_tip", "Папка для хранения базы данных и кэша миниатюр"))
        else:
            self._data_dir_edit.setStyleSheet("border: 2px solid #ff4444;")
            self._data_dir_edit.setToolTip(error_msg)

        # Enable/disable OK button
        if self._settings_ok_btn:
            self._settings_ok_btn.setEnabled(valid)
    def _update_db_info_label(self):
        """Update the database info label with current stats."""
        try:
            db_path = Path(self.catalog.db_path)
            sim_path = Path(self.catalog.similarity_path)
            size_mb = db_path.stat().st_size / (1024 * 1024) if db_path.exists() else 0
            sim_mb = sim_path.stat().st_size / (1024 * 1024) if sim_path.exists() else 0
            photo_count = self.catalog.total_photos()
            folder_count = len(self.catalog.get_folders())
            pal = theme.current()
            muted = pal["muted"]
            # Отдельные «мини-метрики»: подпись приглушена, число выделено,
            # разделители мягкие точки вместо тяжёлых вертикальных черт.
            self._db_info_label.setStyleSheet(
                f"QLabel {{ background: {pal['card_bg']}; border: 1px solid {pal['border']}; "
                f"border-radius: 6px; padding: 8px 10px; }}"
            )
            self._db_info_label.setText(
                f"<span style='color:{muted}'>Библиотека</span> <b>{size_mb:.1f} МБ</b>"
                f" &nbsp;·&nbsp; <span style='color:{muted}'>Кэш</span> <b>{sim_mb:.1f} МБ</b>"
                f" &nbsp;·&nbsp; <span style='color:{muted}'>Фото</span> <b>{photo_count:,}</b>"
                f" &nbsp;·&nbsp; <span style='color:{muted}'>Папок</span> <b>{folder_count:,}</b>"
            )
        except Exception:
            self._db_info_label.setText(t("db_info_unavailable", "Информация о БД недоступна"))
    def _update_cache_info_label(self):
        """Update the cache info label with current cache size."""
        try:
            thumbs_path = Path(self.thumbs_dir)
            if thumbs_path.exists():
                total_size = sum(f.stat().st_size for f in thumbs_path.rglob("*") if f.is_file())
                size_gb = total_size / (1024 ** 3)
                size_mb = total_size / (1024 ** 2)
                if size_gb >= 1:
                    size_str = f"{size_gb:.2f} ГБ"
                else:
                    size_str = f"{size_mb:.1f} МБ"
                ram_mb = self.model.thumb_cache.budget_bytes // (1024 * 1024)
                self._cache_info_label.setText(
                    t("cache_info_fmt", "Текущий размер кэша: {size}  ·  в RAM: {ram} МБ").format(
                size=size_str, ram=ram_mb
            )
                )
            else:
                self._cache_info_label.setText(t("cache_not_created", "Кэш не создан"))
        except Exception:
            self._cache_info_label.setText(t("cache_info_unavailable", "Информация о кэше недоступна"))
    def _restore_cache_scroll_position(self):
        """Restore the scroll position of the cache tab."""
        if hasattr(self, '_cache_scrollbar') and self._cache_scrollbar:
            pos = self.settings.value("cache/scroll_position", 0)
            try:
                self._cache_scrollbar.setValue(int(pos))
            except Exception:
                pass
    def _save_cache_scroll_position(self, value: int):
        """Save the scroll position of the cache tab."""
        self.settings.setValue("cache/scroll_position", value)
    def _clear_cache(self):
        reply = QMessageBox.question(
            self, t("clear_cache_title", "Очистить кэш"),
            t("clear_cache_question", "Удалить все файлы кэша миниатюр? Они будут пересозданы при необходимости."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            thumbs_path = Path(self.thumbs_dir)
            if thumbs_path.exists():
                shutil.rmtree(thumbs_path)
                thumbs_path.mkdir(parents=True)
            self.catalog.clear_all_thumbs()
            self.model.thumb_cache.clear()
            self._update_cache_info_label()
            self._request_visible_thumbs()
            QMessageBox.information(self, t("done_short", "Готово"), t("cache_cleared_msg", "Кэш очищен"))
        except Exception as exc:
            QMessageBox.critical(self, t("error", "Ошибка"), t("clear_cache_failed_fmt", "Не удалось очистить кэш: {error}").format(error=exc))

    def _clear_feature_cache(self):
        """Очистить только кэш ORB-признаков, не затрагивая миниатюры."""
        reply = QMessageBox.question(
            self,
            t("clear_feature_cache_title", "Очистить кэш признаков"),
            t(
                "clear_feature_cache_question",
                "Удалить все файлы кэша ORB-признаков? Они будут пересозданы при необходимости.",
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            from app.features import clear_feature_cache

            removed, freed = clear_feature_cache(self.catalog.features_dir)
            QMessageBox.information(
                self,
                t("done_short", "Готово"),
                t(
                    "feature_cache_cleared_fmt",
                    "Кэш признаков очищен: удалено файлов {count}, освобождено {mb:.1f} МБ",
                ).format(count=removed, mb=freed / 1024 ** 2),
            )
        except Exception as exc:
            QMessageBox.critical(
                self,
                t("error", "Ошибка"),
                t(
                    "clear_feature_cache_failed_fmt",
                    "Не удалось очистить кэш признаков: {error}",
                ).format(error=exc),
            )

    def _confirm_regen_video_previews(self) -> bool:
        answer = QMessageBox.question(
            self,  # type: ignore[arg-type]
            t("regen_previews_title", "Обновить превью видео"),
            t("regen_previews_question", "Пересчитать превью всех видео? Старые файлы будут удалены."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes
    def _regen_video_previews(self, on_progress, cancel=None) -> int:
        """Сбросить превью всех видео: удалить файлы и очистить thumb в БД.

        Выполняется в фоновом потоке (см. ``_run_with_progress``), поэтому
        здесь нет ни диалогов, ни доступа к виджетам — только колбэк прогресса
        и необязательная проверка отмены между пачками. Возвращает число
        обработанных видео (при отмене — меньшe общего).
        """
        items = self.catalog.video_photo_paths()
        total = len(items)
        done = 0
        for i in range(0, total, 500):
            if cancel is not None and cancel():
                break
            chunk = items[i:i + 500]
            paths = [p for p, _ in chunk]
            for _p, thumb in chunk:
                if thumb and os.path.exists(thumb):
                    try:
                        os.remove(thumb)
                    except OSError:
                        logger.debug("не удалось удалить превью %s", thumb, exc_info=True)
            self.catalog.reset_video_thumbs(paths)
            done += len(chunk)
            on_progress(done, total)
        return done
    def _after_regen_video_previews(self, done: int, cancelled: bool = False):
        """UI-часть после фонового сброса: сбросить кэш миниатюр в памяти."""
        self.model.thumb_cache.clear()
        self._request_visible_thumbs()
        text = (
            t("regen_cancelled_fmt", "Обновление превью отменено, обработано: {done} видео").format(done=done)
            if cancelled
            else t("regen_done_fmt", "Пересчитано превью: {done} видео").format(done=done)
        )
        self.statusBar().showMessage(text, 8000)
    def _thumb_ram_budget(self) -> int:
        """Бюджет RAM под кэш миниатюр (T4.5)."""
        return as_int(
            self.settings.value("thumbs/ram_budget_mb", 150), 150
        )
    def _thumb_cache_limit(self) -> int:
        mode = str(self.settings.value("thumbs/cache_mode", "custom"))
        if mode == "current":
            return 10**9
        return max(1, as_int(self.settings.value("thumbs/cache_count", 200), 200))
    def _enforce_thumb_cache_limit(self) -> int:
        """Удалить самые старые миниатюры, если кэш превышает лимит (LRU)."""
        thumbs = self.thumbs_dir
        if not os.path.isdir(thumbs):
            return 0
        max_mb = as_int(self.settings.value("thumbs/cache_max_mb", 500), 500)
        max_bytes = max_mb * 1024 * 1024
        files = []
        total = 0
        try:
            for name in os.listdir(thumbs):
                fp = os.path.join(thumbs, name)
                if not os.path.isfile(fp):
                    continue
                st = os.stat(fp)
                files.append((fp, st.st_size, st.st_mtime))
                total += st.st_size
        except OSError:
            return 0
        if total <= max_bytes:
            self.statusBar().showMessage(
                t("thumb_cache_status_fmt", "Кэш миниатюр: {used} МБ (лимит {limit} МБ)").format(
                    used=total // (1024 * 1024), limit=max_mb
                ), 5000
            )
            return 0
        # старые файлы первыми; referenced тоже можно удалить, но тогда нужно
        # сбросить ссылку в БД, иначе карточка навсегда останется без превью
        files.sort(key=lambda x: x[2])
        removed = 0
        removed_paths: list[str] = []
        for fp, size, _mtime in files:
            if total <= max_bytes:
                break
            try:
                os.remove(fp)
                total -= size
                removed += 1
                removed_paths.append(fp)
            except OSError:
                continue
        if removed_paths:
            try:
                self.catalog.clear_thumb_references(removed_paths)
            except Exception:
                logger.debug("clear_thumb_references failed", exc_info=True)
        self.statusBar().showMessage(
            t("thumb_cache_removed_fmt", "Удалено {removed} файлов кэша. Осталось {left} МБ").format(
                removed=removed, left=total // (1024 * 1024)
            ), 5000
        )
        return removed
    def _cleanup_orphan_thumbs(self) -> int:
        """Удалить файлы кэша миниатюр, на которые не ссылается база.

        Свежие файлы (моложе суток) не трогаем: они могут быть результатом
        генерации, ещё не записанной в каталог. Возвращает число удалённых.
        """
        thumbs = self.thumbs_dir
        if not os.path.isdir(thumbs):
            return 0
        used = {
            os.path.basename(t)
            for t in self.catalog.referenced_thumbs()
            if t
        }
        cutoff = time.time() - 24 * 3600
        removed = 0
        try:
            names = os.listdir(thumbs)
        except OSError:
            return 0
        for name in names:
            if name in used:
                continue
            fp = os.path.join(thumbs, name)
            try:
                if not os.path.isfile(fp) or os.path.getmtime(fp) >= cutoff:
                    continue
                os.remove(fp)
                removed += 1
            except OSError:
                continue
        return removed
    def _cleanup_orphan_thumbs_background(self):
        # фоновая уборка сиротских превью
        def run():
            try:
                removed = self._cleanup_orphan_thumbs()
            except Exception:
                logger.debug("orphan thumbs cleanup failed", exc_info=True)
                return
            try:
                self.orphanThumbsRemoved.emit(removed)
            except RuntimeError:
                # окно уже закрыто — сообщать некому
                pass

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()
    def _populate_search_index_background(self):
        """Дозаполнить FTS5 для строк, появившихся до миграции/пересоздания индекса."""
        if getattr(self, "_closing", False):
            return

        def run():
            try:
                self.catalog.populate_fts()
            except Exception:
                logger.debug("FTS backfill failed", exc_info=True)

        t = threading.Thread(target=run, name="fts-backfill", daemon=True)
        self._maintenance_threads.append(t)
        t.start()

    def _cleanup_features_background(self):
        """Ограничить кэш ORB-признаков по размеру и возрасту."""
        from app.features import prune_feature_cache

        max_gb = as_int(self.settings.value("features/max_size_gb", 50), 50)

        def run():
            try:
                prune_feature_cache(self.catalog.features_dir, max_bytes=max_gb * 1024 ** 3)
            except Exception:
                logger.debug("feature cache cleanup failed", exc_info=True)

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()
    def _vacuum_after_migration(self):
        """Освободить место в catalog.db после переноса таблиц кеша."""
        def run():
            if self._closing:
                return
            try:
                logger.info("VACUUM после миграции кеша в similarity.db…")
                self.catalog.optimize(cancel=lambda: self._closing)
                logger.info("VACUUM после миграции завершён")
            except Exception:
                logger.exception("VACUUM после миграции не удался")

        t = threading.Thread(target=run, daemon=True)
        self._maintenance_threads.append(t)
        t.start()
    def _ft_apply_enabled_temp(self):
        # сборка временного набора
        self._ft_enabled_temp = {ext for ext, cb in self._ft_checks.items() if cb.isChecked()}
    def _ft_on_toggle_group(self, checks: list[QCheckBox], btn: PushButton):
        any_unchecked = any(not cb.isChecked() for cb in checks)
        for cb in checks:
            cb.setChecked(any_unchecked)
        btn.setText("Снять выделение" if any_unchecked else "Выделить всё")
    def _ft_update_toggle_text(self, checks: list[QCheckBox], btn: PushButton):
        all_checked = all(cb.isChecked() for cb in checks)
        btn.setText("Снять выделение" if all_checked else "Выделить всё")
    def _on_orphan_thumbs_removed(self, count: int):
        self.statusBar().showMessage(t("orphan_thumbs_removed_fmt", "Удалено сиротских миниатюр: {count}").format(count=count), 5000)
    def _reset_duplicates_cache(self):
        reply = QMessageBox.question(
            self, "Сбросить кэш дубликатов",
            "Удалить все сохранённые группы точных и похожих дубликатов из кэша базы данных?\nПоиск придётся запускать заново.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.catalog.clear_duplicate_cache()
        QMessageBox.information(self, "Готово", "Кэш дубликатов очищен")
