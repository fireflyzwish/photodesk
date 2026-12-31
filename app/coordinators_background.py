"""Оркестрация фоновых подсистем: сканирование, хеширование, бэкап, очередь задач.

Вынесено из ``MainWindow`` на этапе 3 архитектурного рефакторинга.
Методы остаются методами того же объекта (миксин), поэтому обращения
к UI-атрибутам и сигналам работают как раньше.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import Q_ARG, QCoreApplication, QMetaObject, Qt, QTimer
from PySide6.QtWidgets import QMessageBox

from app import scan_settings
from app.config import as_bool
from app.i18n import t
from app.mixins_base import MixinBase
from app.paths import _is_under
from app.ui.task_queue import TaskPriority

logger = logging.getLogger(__name__)


class BackgroundCoordinatorMixin(MixinBase):
    def _startup_load(self):
        # таймер старта мог сработать уже во время закрытия: внутри closeEvent
        # есть processEvents(), который доставляет отложенные таймеры. Повторная
        # загрузка дерева/папки после stop()/wait() оставляет работающий QThread
        # и роняет процесс на выходе (подтверждено регрессом test_tree_empty).
        if self._closing or self._startup_done or self._user_navigated:
            return
        self._startup_done = True
        if self._restore_tree_pending:
            self._restore_tree_pending = False
            self._rebuild_tree()
        if (
            self._current_folder is None
            and not self._search_text.strip()
            and not self._current_tag
        ):
            startup = str(self.settings.value("view/startup_page", "start"))
            load_overview = startup != "start"
            self._start_page_active = not load_overview
            if not load_overview:
                # страховка: если фоновый сигнал позже переключит вид — вернуть пустую
                QTimer.singleShot(3000, self._enforce_start_page)
                self.stack.setCurrentWidget(self.empty)
                self._panel_title.setText(t("start_page_title", "Стартовая страница"))
                self.stats_bar.hide()
                saved = None
            else:
                saved = getattr(self, "_restored_folder", None)
            if saved:
                self._current_folder = saved
                if not self.tree.select_path(saved):
                    self._on_folder_selected(saved)
            elif load_overview:
                self._load_overview()
        cfg = scan_settings.load(self.settings)
        if cfg["scan/startup"]:
            QTimer.singleShot(cfg["scan/startup_delay_s"] * 1000, lambda: self._scan_all(False))
        self._scan_ctrl.apply_settings()
        if not cfg["scan/startup"] or not self.catalog.list_roots():
            QTimer.singleShot(5000, self._maybe_start_hashing)

    def _enforce_start_page(self):
        """Вернуть чистую стартовую, если её переключили фоновые сигналы."""
        if self._closing or self._user_navigated or not self._start_page_active:
            return
        if self.stack.currentWidget() is not self.empty:
            self.stack.setCurrentWidget(self.empty)
            self._panel_title.setText(t("start_page_title", "Стартовая страница"))
            self.stats_bar.hide()

    def _on_scan_cancelled(self, root: str):
        if self._closing:
            return
        self._unmark_scanning(root)
        self._scan_modes.pop(root, None)
        self._scan_visited.pop(root, None)
        self._refresh_hash_pause_state()
        self._update_scan_indicator()
        # хеширование ждало окончания скана: если скан отменён, его нужно либо
        # запустить, либо убрать «вечную» строку ожидания из очереди
        if not self._scanning_roots_snapshot():
            # строка скана снимается только здесь: при отмене foldersScanned
            # уже не придёт, и задача осталась бы «выполняющейся» навсегда
            self._task_queue.remove_task("scan")
            if self._hash_cancel_requested or not self._hash_enabled():
                self._task_queue.remove_task("hash")
            elif not self._hash_svc.running:
                self._maybe_start_hashing()
        self.statusBar().showMessage(t("scan_cancelled_fmt", "Сканирование отменено: {root}").format(root=root), 5000)
    def _cancel_active_scans(self):
        """Попросить воркер прервать все идущие сканы (кнопка «Отмена»).

        Именно прямой вызов, а не ``invokeMethod``: пока ``_scan`` работает,
        цикл событий потока воркера занят, и отложенный слот выполнится только
        после завершения скана — то есть «Отмена» опоздала бы.
        """
        for root in self._scanning_roots_snapshot():
            self._worker.request_cancel(root)
    def _on_task_cancelled(self, key: str):
        # Отмена в очереди должна дойти и до фонового потока операции:
        # иначе строка исчезнет, а поток продолжит сканировать/оптимизировать
        op_thread = getattr(self, "_op_thread", None)
        if op_thread is not None and op_thread.isRunning():
            expected = "scan" if op_thread.op == "scan" else f"op_{op_thread.op}"
            if key == expected:
                op_thread.cancel()
        if key == "scan":
            self._cancel_active_scans()
            # строку убирает _on_scan_cancelled, когда воркер реально прервался:
            # иначе запоздавший прогресс успел бы вернуть её обратно
        elif key == "hash":
            self._hash_cancel_requested = True
            self._hash_svc.stop()
            self._task_queue.remove_task("hash")
            # Hash service stopped - check if we can resume other tasks
            self._task_queue.set_status("hash", "cancelled")
        elif key == "duplicates":
            if self._dup_page is not None:
                self._dup_page._stop_search()
            self._task_queue.remove_task("duplicates")
            # Duplicates search cancelled - resume any paused high-priority tasks
            self._task_queue.set_status("duplicates", "cancelled")
        elif key == "ml":
            self._ml_rescan_requested = False
            self._ml_restart_requested = False
            indexer = getattr(self, "_ml_indexer", None)
            if indexer is not None:
                indexer.stop()
    def _on_task_pause_requested(self, key: str):
        """Handle user clicking pause/resume on a task."""
        if key == "hash":
            if self._hash_svc.running:
                # Check if paused - if so, resume; if running, pause
                if self._hash_svc.paused:
                    self._hash_svc.update_pause_state(False)
                    self._task_queue.set_status("hash", "running")
                else:
                    self._hash_svc.update_pause_state(True)
                    self._task_queue.set_status("hash", "paused")
        elif key == "duplicates":
            ctrl = self._dup_page._new_ctrl if self._dup_page is not None else None
            if ctrl is not None and ctrl.searching:
                if ctrl.is_paused:
                    ctrl.resume()
                    self._task_queue.set_status("duplicates", "running")
                else:
                    ctrl.pause()
                    self._task_queue.set_status("duplicates", "paused")
        elif key == "scan":
            if self._worker is not None:
                if self._worker.is_paused:
                    self._worker.resume_scan()
                    self._task_queue.set_status("scan", "running")
                else:
                    self._worker.pause_scan()
                    self._task_queue.set_status("scan", "paused")
        elif key == "ml":
            indexer = getattr(self, "_ml_indexer", None)
            if indexer is not None and getattr(indexer, "running", False):
                if getattr(indexer, "paused", False):
                    indexer.resume()
                    self._task_queue.set_status("ml", "running")
                else:
                    indexer.pause()
                    self._task_queue.set_status("ml", "paused")
    def _on_task_queue_closed(self):
        """Панель скрыта пользователем; автоскрытие при пустой очереди остаётся включённым."""
        self._task_queue.hide()
    def _stop_worker(self):
        worker = getattr(self, "_worker", None)
        if worker is not None:
            try:
                worker.shutdown()
            except Exception:
                logger.debug("worker shutdown failed", exc_info=True)
        thread = getattr(self, "_thread", None)
        if thread is not None and thread.isRunning():
            thread.quit()
            # quit() не прерывает уже выполняющийся слот: активный скан
            # завершается только по флагу отмены из worker.shutdown().
            # Ждём реального выхода — иначе QThread уничтожится работающим,
            # и Qt аварийно завершит процесс ("Destroyed while running").
            deadline = time.monotonic() + 15.0
            while thread.isRunning() and time.monotonic() < deadline:
                thread.wait(50)
                QCoreApplication.processEvents()
            if thread.isRunning():
                logger.error("worker thread did not stop in 15 s — terminating")
                thread.terminate()
                thread.wait(1000)
    def _wait_background_thread(self, thread, timeout: float, label: str):
        """Дождаться/остановить QThread, запущенный из меню (скан, оптимизация).

        Такие потоки не имеют родителя и держатся только ссылкой из окна —
        без ожидания они уничтожались работающими и валили приложение.
        """
        if thread is None or not thread.isRunning():
            return
        thread.quit()
        deadline = time.monotonic() + timeout
        while thread.isRunning() and time.monotonic() < deadline:
            thread.wait(50)
            QCoreApplication.processEvents()
        if thread.isRunning():
            logger.error("%s thread did not stop in %.0f s — terminating", label, timeout)
            thread.terminate()
            thread.wait(1000)
    def _mark_scanning(self, root: str):
        with self._scanning_roots_lock:
            self._scanning_roots.add(root)
    def _unmark_scanning(self, root: str):
        with self._scanning_roots_lock:
            self._scanning_roots.discard(root)
    def _is_scanning(self, root: str) -> bool:
        with self._scanning_roots_lock:
            return root in self._scanning_roots
    def _scanning_roots_snapshot(self) -> list[str]:
        with self._scanning_roots_lock:
            return list(self._scanning_roots)
    def _scan_root(self, root: str, full: bool = False, select: bool = True):
        if self._closing or self._is_scanning(root):
            return False
        if select:
            # открытие папки пользователем делает её отслеживаемым корнем;
            # это осознанный переход, снимаем защиту стартовой страницы
            self._start_page_active = False
            self._user_navigated = True
            root_n = os.path.normpath(root)
            known = {os.path.normpath(r["path"]) for r in self.catalog.list_roots()}
            if root_n not in known:
                self.catalog.add_root(root_n, "always")
                self._rebuild_tree()
        self._mark_scanning(root)
        self._scan_modes[root] = full
        self._scan_visited[root] = 0
        # Показать результат скана в сетке, только если пользователь ещё не
        # выбрал папку (фоновый авто-скан не должен перехватывать выбор).
        if select and self._current_folder is None:
            self._pending_select_root: str | None = root
        self._update_scan_indicator()
        QMetaObject.invokeMethod(
            self._worker, "scanRoot", Qt.ConnectionType.QueuedConnection,
            Q_ARG(str, root), Q_ARG(bool, full),
        )
        self._task_queue.add_task("scan", t("scanning_fmt", "Сканирование: {root}").format(root=root), priority=TaskPriority.HIGH, pausable=True)
        return True
    def _auto_scan(self):
        """Фоновое обновление корней в режиме «сканировать всегда»."""
        self._scan_ctrl.auto_scan()
    def _scan_all(self, full: bool):
        if self._closing:
            return
        roots = self.catalog.list_roots()
        if not roots:
            return
        started = 0
        for r in roots:
            # Автоскан при запуске касается только режима «сканировать всегда»:
            # once/off не должны обновляться сами (off вообще не должен
            # возвращать удалённые из базы файлы).
            if r.get("mode", "always") != "always":
                continue
            # фоновый автопрогон не должен «открывать» папку в ленте
            if self._is_scanning(r["path"]):
                continue
            self._scan_root(r["path"], full, select=False)
            started += 1
            if full:
                scan_settings.mark_full_done(self.settings, r["path"])
        if full:
            self.settings.sync()
        if started:
            self._task_queue.add_task(
                "scan",
                t("full_scan", "Полное сканирование") if full else t("fast_scan", "Быстрое сканирование"),
                priority=TaskPriority.HIGH, pausable=True,
            )
        else:
            # Нет корней в режиме «сканировать всегда»: скан не запустится,
            # но это не должно оставлять «вечную» строку scan и мешать
            # обработке уже ожидающих хешей.
            QTimer.singleShot(0, self._maybe_start_hashing)
    def _on_folder_scanned(self, root: str, folders: dict[str, int]):
        self.catalog.replace_root_scan(root, folders)
        self._scan_visited[root] = len(folders)
        self._task_queue.update_task("scan", self._scan_visited[root], 0, t("scanning_folders_fmt", "Сканирование: {root} · папок: {count}").format(root=root, count=len(folders)))
        self._rebuild_tree()
        # Если открыта папка внутри этого корня — подтянуть изменения с диска
        # (новые фото/подпапки). Поиск и лента тегов не перетираются.
        cur = self._current_folder
        if (
            cur
            and not self._search_text.strip()
            and not self._current_tag
            and not self._all_tags_view
            and (
                os.path.normpath(cur) == os.path.normpath(root)
                or _is_under(cur, root)
            )
        ):
            self._reload_current_folder()
        elif (
            not cur
            and not self._pending_select_root
            and not self._search_text.strip()
            and not self._current_tag
            and not self._all_tags_view
            and not getattr(self, "_start_page_active", False)
        ):
            # обзор открыт — подтянуть новые фото из просканированного корня.
            # На чистой стартовой странице не «автокликаем» по корню.
            self._load_overview()
    def _on_scan_changes(self, root: str, added: int, updated: int, removed: int):
        """Запомнить, что скан изменил состав библиотеки (нужны hash/ML)."""
        if self._closing:
            return
        if added or updated or removed:
            self._scan_had_changes = True

    def _request_new_photo_processing(self):
        """Пересчитать хеши и ML-эмбеддинги для новых/изменённых фото."""
        if self._closing:
            return
        if self._hash_enabled() and not self._hash_cancel_requested:
            if self._hash_svc.running:
                # start() у HashService выставляет _restart: после текущего
                # прохода будет ещё один и захватит только что добавленные строки
                self._hash_svc.start()
            else:
                self._maybe_start_hashing()
        request_ml = getattr(self, "_request_ml_index_update", None)
        if callable(request_ml):
            request_ml()

    def _on_root_folders_scanned(self, root: str):
        if self._closing:
            return
        self._unmark_scanning(root)
        self._scan_modes.pop(root, None)
        self._scan_visited.pop(root, None)
        self._reading_dirs.discard(root)
        self._last_scan_done = root
        self._update_scan_indicator()
        self._task_queue.remove_task("scan")
        # показать просканированную папку, если её ждали (открытие/добавление)
        pending = self._pending_select_root
        if pending and os.path.normpath(pending) == os.path.normpath(root):
            self._pending_select_root = None
            if self._current_folder is None and not self.tree.select_path(pending):
                # папки может не быть в дереве (например, сканирование вне
                # отслеживаемых корней) — показать её содержимое напрямую
                self._on_folder_selected(pending)
        if not self._scanning_roots_snapshot():
            changed = bool(getattr(self, "_scan_had_changes", False))
            self._scan_had_changes = False
            self._invalidate_search_cache()
            if self._hash_cancel_requested or not self._hash_enabled():
                self._task_queue.remove_task("hash")
            elif not self._hash_svc.running:
                self._maybe_start_hashing()
            elif changed:
                # Текущий проход уже мог пройти новые строки; просим ещё один
                self._hash_svc.start()
            if changed:
                request_ml = getattr(self, "_request_ml_index_update", None)
                if callable(request_ml):
                    request_ml()
            self._schedule_wal_checkpoint()
    def _on_photos_scanned(self, root: str, photos: list):
        count = len(photos or [])
        self._task_queue.update_task("scan", count, 0, t("scanning_photos_fmt", "Сканирование: {root} · фото: {count}").format(root=root, count=count))
    def _on_worker_progress(self, *args):
        # Handle both signal emission (single string) and direct calls (done, total, msg)
        if len(args) == 1 and isinstance(args[0], str):
            # Signal emission: just a message
            msg = args[0]
            self._task_queue.update_task("scan", 0, 0, msg)
        elif len(args) >= 3:
            # Direct call: done, total, msg
            done, total, msg = args[0], args[1], args[2]
            self._task_queue.update_task("scan", done, total, msg)
    def _hash_enabled(self) -> bool:
        return as_bool(self.settings.value("hash/enabled", True), True)
    def _on_hash_toggled(self, enabled: bool):
        self.settings.setValue("hash/enabled", enabled)
        self.settings.sync()
        if enabled:
            # включение тумблера — это и есть команда «продолжай»: снимаем
            # прошлую отмену, иначе галочка выглядела бы мёртвой
            self._hash_cancel_requested = False
            if not self._hash_svc.running:
                self._maybe_start_hashing()
        elif self._hash_svc.running:
            self._hash_svc.stop()
            self._task_queue.remove_task("hash")
    def _maybe_start_hashing(self):
        if self._closing:
            return
        if self._hash_svc.running or not self._hash_enabled() or self._hash_cancel_requested:
            return
        self._hash_svc.start()
        self._task_queue.add_task("hash", t("hashing_title", "Хеширование"), priority=TaskPriority.HIGH, pausable=True)
    def _on_hash_progress(self, done: int, total: int, current: str):
        if self._hash_cancel_requested:
            # запоздавший сигнал из уже остановленного потока
            return
        self._hash_done_total = (done, total)
        self._task_queue.update_task("hash", done, total, t("processed_fmt", "Обработано: {done} из {total}").format(done=done, total=total))
    def _on_hash_state(self, state: str):
        # HashService отдаёт running | paused | idle | error (см. hashservice.py)
        if state == "idle":
            self._task_queue.set_status("hash", "completed")
            self._task_queue.remove_task("hash")
            self._last_hash_done = time.strftime("%Y-%m-%d %H:%M")
            self._schedule_wal_checkpoint()
        elif state == "error":
            self._task_queue.set_status("hash", "failed")
            self._task_queue.remove_task("hash")
            self.statusBar().showMessage(t("hash_error_status", "Хеширование прервано ошибкой (см. журнал)"), 8000)
        elif state == "running":
            self._task_queue.set_status("hash", "running")
        elif state == "paused":
            self._task_queue.set_status("hash", "paused")
    def _rehash_all(self):
        # Сначала останавливаем текущий проход и дожидаемся его: иначе старый
        # поток успел бы записать старые хеши уже после очистки кэша.
        if self._hash_svc.running:
            self._hash_svc.stop_and_wait(10.0)
        self._hash_cancel_requested = False
        try:
            self.catalog.clear_hash_cache()
        except Exception:
            logger.warning("не удалось очистить кэш хешей", exc_info=True)
        # После полного прохода кэш снова актуален — обычный режим «только
        # новые или изменённые» восстанавливается.
        self.settings.setValue("hash/rebuild_only_new", True)
        self.settings.sync()
        self._hash_svc.start()
        self._task_queue.add_task("hash", t("full_rehash", "Полное хеширование"), priority=TaskPriority.HIGH, pausable=True)
    def _refresh_hash_pause_state(self):
        if self._dup_page is not None and self._dup_page.searching:
            if self._hash_svc.running:
                self._hash_svc.pause()
        else:
            if self._hash_svc.paused:
                self._hash_svc.resume()
    def _apply_scan_settings(self):
        self._scan_ctrl.apply_settings()
    def _backup_now(self):
        self._backup_service.backup_now()
        self.statusBar().showMessage(t("backup_started", "Бэкап запущен…"), 3000)
    def _apply_backup_enabled(self, enabled: bool):
        """Включить/выключить автоматический бэкап из диалога настроек."""
        if enabled:
            self._backup_service.start()
        else:
            self._backup_service.pause()

    def _schedule_wal_checkpoint(self, delay_ms: int = 3000):
        """Отложенный фоновый checkpoint, чтобы не мешать обновлению UI после скана."""
        if getattr(self, "_closing", False):
            return
        now = time.monotonic()
        last = getattr(self, "_wal_last_request", 0.0)
        if now - last < 5.0:
            return
        self._wal_last_request = now
        QTimer.singleShot(delay_ms, self._wal_checkpoint_background)

    def _wal_checkpoint_background(self):
        """Слить и обрезать WAL в фоне после сканов/индексации или по таймеру.

        Не блокирует UI; одновременные запуски не плодятся, а поток остаётся
        в _maintenance_threads, чтобы closeEvent его дождался.
        """
        if getattr(self, "_closing", False):
            return
        prev = getattr(self, "_wal_checkpoint_thread", None)
        if prev is not None and prev.is_alive():
            return

        def run():
            try:
                ok = self.catalog.wal_checkpoint(truncate=True)
                if not ok:
                    logger.debug("WAL checkpoint: база занята, повторим позже")
            except Exception:
                logger.debug("WAL checkpoint failed", exc_info=True)

        th = threading.Thread(target=run, name="wal-checkpoint", daemon=True)
        self._wal_checkpoint_thread = th
        threads = getattr(self, "_maintenance_threads", None)
        if threads is not None:
            threads.append(th)
        th.start()
    def _restore_backup(self):
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, t("backup_choose_file", "Выбрать файл бэкапа БД"), str(Path.home()), "SQLite DB (*.db)"
        )
        if not path:
            return
        reply = QMessageBox.question(
            self, t("restore_title", "Восстановление"),
            t("restore_question", "Восстановить БД из выбранного файла? Приложение будет закрыто. Текущая БД будет перезаписана."),
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        # Перед подменой файлов ОБЯЗАТЕЛЬно остановить всех писателей:
        # иначе фоновые потоки продолжат писать в уже заменённую БД, а старые
        # WAL-фреймы применятся к чужому файлу. Восстановление должно чинить
        # данные, а не добивать их.
        self._closing = True
        for stop in (
            lambda: self._scan_ctrl.stop(),
            lambda: self._backup_service.stop(),
            lambda: self._stop_ml_index(),
            lambda: self._hash_svc.stop_and_wait(10.0),
            lambda: self._lib_ctrl.stop(),
            lambda: self._search_ctrl.stop(),
            lambda: self.model.stop_fetching(),
            lambda: self.photo_page.shutdown(5.0),
            lambda: self._stop_worker(),
            lambda: self._lib_ctrl.loader.wait(8000),
            lambda: self._search_ctrl.loader.wait(8000),
            lambda: self._wait_background_thread(
                getattr(self, "_op_thread", None), 10.0, "operation"
            ),
        ):
            try:
                stop()
            except Exception:
                logger.debug("shutdown step before restore failed", exc_info=True)
        if self._dup_page is not None:
            try:
                self._dup_page.shutdown()
            except Exception:
                logger.debug("duplicates shutdown before restore failed", exc_info=True)

        # резервная копия текущего (ещё не тронутого) состояния
        try:
            self.catalog.backup()
        except Exception:
            logger.debug("pre-restore backup failed", exc_info=True)

        picked = Path(path)
        sim_src: Path | None = None
        # Только парный файл backup-пары catalog_*.db → similarity_*.db.
        # Для произвольного имени (backup.db) replace() возвращал тот же
        # путь, и similarity.db подменялся копией catalog.db.
        if "catalog" in picked.stem:
            candidate = picked.with_name(
                picked.stem.replace("catalog", "similarity", 1) + picked.suffix
            )
            if candidate != picked and candidate.is_file():
                sim_src = candidate
        try:
            self.catalog.restore_from_backup(
                path, str(sim_src) if sim_src is not None else None
            )
        except Exception as exc:
            # Сервисы уже остановлены — продолжать работу с полумёртвым
            # приложением нельзя, поэтому закрываемся в любом случае.
            QMessageBox.critical(
                self, t("error", "Ошибка"), t("restore_failed_fmt", "Не удалось восстановить: {error}\nПриложение будет закрыто.").format(error=exc)
            )
            self.close()
            return
        QMessageBox.information(self, t("done_short", "Готово"), t("restore_done", "БД восстановлена. Приложение закроется."))
        self.close()
    def _show_duplicates_queue(self):
        """Показать очередь на время поиска; пустую панель не воскрешаем."""
        panel = self._task_queue
        panel._viewer_active = False
        if panel._tasks and not panel.isVisible():
            panel.show()
        self._position_task_queue()

    def _on_dup_phase(self, text: str):
        self._dup_phase = text
        self._show_duplicates_queue()
        self._task_queue.add_task("duplicates", t("duplicates_search_title", "Поиск дубликатов"), priority=TaskPriority.NORMAL, pausable=True)
        self._task_queue.update_task("duplicates", 0, 0, text)

    def _on_dup_progress(self, done: int, total: int, name: str):
        self._show_duplicates_queue()
        phase = self._dup_phase or t("search_word_short", "Поиск")
        self._task_queue.add_task("duplicates", t("duplicates_search_title", "Поиск дубликатов"), priority=TaskPriority.NORMAL, pausable=True)
        # Контроллер этапа А передаёт в name оценку времени; старые этапы
        # передают просто файлы/пары — их тоже показываем как подсказку.
        suffix = f" · {name}" if name and not name.startswith("/") else ""
        self._task_queue.update_task(
            "duplicates", done, total, f"{phase} · обработано: {done} из {total}{suffix}"
        )
