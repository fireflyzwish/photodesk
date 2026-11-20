"""Фоновое хеширование библиотеки.

Считает отпечатки (dHash для похожих, SHA-256 для файлов с «близнецами» по
размеру — кандидатов в точные дубликаты) и кладёт их в кэш file_hashes. Поиск
дубликатов потом берёт всё из кэша и не хеширует заново.

Идёт в отдельном потоке с фоновым приоритетом (на Windows — ещё и фоновый
приоритет диска), ставится на паузу на время сканирования папок и поиска
дубликатов, возобновляется сам и продолжает с того места, где остановился:
учитывается только то, чего в кэше ещё нет или что изменилось.
"""

import atexit
import logging
import os
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Signal

from app.hashing import block_hash_file, dhash_file, sha256_file

logger = logging.getLogger(__name__)

BATCH = 64     # файлов за один заход (и одна запись в базу)
WORKERS = 2    # потоки хеширования: фон не должен занимать все ядра
PAUSE_POLL_S = 1.0

# Экземпляры, у которых окно закрылось без stop_and_wait (например, тесты
# с sys.exit): останавливаем их до выхода интерпретатора, иначе ThreadPoolExecutor
# аварийно закроется первым и живой поток упадёт при завершении процесса.
_SERVICES: weakref.WeakSet["HashService"] = weakref.WeakSet()


@atexit.register
def _shutdown_all_services():
    for service in list(_SERVICES):
        try:
            service.stop_and_wait(2.0)
        except Exception:
            logger.debug("hash service atexit shutdown failed", exc_info=True)


def _lower_priority():
    """Фоновый приоритет потока (CPU и диск) — только Windows; иначе без эффекта."""
    try:
        import ctypes

        k32 = ctypes.windll.kernel32
        k32.SetThreadPriority(k32.GetCurrentThread(), 0x00010000)  # THREAD_MODE_BACKGROUND_BEGIN
    except Exception:
        logger.debug("swallowed exception", exc_info=True)
        pass


class HashService(QObject):
    progress = Signal(int, int, float)  # сделано, всего, файлов в секунду
    stateChanged = Signal(str)          # running | paused | idle

    def __init__(self, catalog, should_pause=None, parent=None):
        super().__init__(parent)
        self._catalog = catalog
        self._should_pause = should_pause or (lambda: False)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._restart = False
        self._paused = False
        # Защита от чтения mutable состояния UI-потока (_scanning_roots,
        # page.searching) без синхронизации. Все проверки паузы идут через
        # этот замок, чтобы избежать гонки данных между потоком хеширования
        # и главным потоком приложения.
        self._pause_lock = threading.Lock()
        self._priority_paths: list[str] = []
        self._current_scope: str | None = None
        self._priority_lock = threading.Lock()
        _SERVICES.add(self)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def paused(self) -> bool:
        with self._pause_lock:
            return self._paused

    def start(self):
        """Запустить проход (если ещё не идёт).

        Если предыдущий проход остановлен, но его поток ещё не вышел (стоп
        срабатывает между пачками), новый проход стартует сразу после него —
        иначе запрос на перехеширование молча терялся бы.
        """
        with self._lock:
            if self.running:
                # Поток ещё жив (в том числе уже выходит из _run). Запрос на
                # проход нельзя терять: если просто вернуться, а поток в этот
                # момент завершится, новые файлы останутся нехешированными.
                # Флаг перезапуска гарантирует ещё один проход после выхода.
                self._restart = True
                return
            self._stop.clear()
            self._spawn()

    def _spawn(self):
        self._thread = threading.Thread(target=self._main, daemon=True)
        self._thread.start()

    def _main(self):
        stopped = False
        ok = False
        try:
            ok = self._run()
        finally:
            restart = False
            with self._lock:
                if self._restart:
                    self._restart = False
                    self._stop.clear()
                    self._spawn()
                    restart = True
                stopped = self._stop.is_set()
        # Финальный статус — только здесь: _run может завершиться и из-за
        # перезапуска (тогда «idle» был бы ложным) или из-за отмены.
        if restart or stopped:
            return
        try:
            self.stateChanged.emit("idle" if ok else "error")
        except RuntimeError:
            # окно уже закрыто — сообщать некому
            pass

    def stop(self):
        with self._lock:
            self._restart = False
        self._stop.set()

    def stop_and_wait(self, timeout: float = 10.0) -> bool:
        """Остановить службу и дождаться завершения потока (с таймаутом).

        Таймаут увеличен до 10 с, потому что поток может обрабатывать большой
        файл. Возвращает True, если поток реально завершился; иначе он
        останется демоном и может дописать пачку уже после закрытия окна.
        """
        # Снимаем и отложенный перезапуск: иначе поток в своём finally снова
        # запустил бы хеширование уже после закрытия окна.
        with self._lock:
            self._restart = False
        self._stop.set()
        thread = self._thread
        if thread is None:
            return True
        if thread.is_alive():
            thread.join(timeout)
        if thread.is_alive():
            logger.warning(
                "HashService thread did not stop within %.1f s — it may keep running",
                timeout,
            )
            return False
        return True

    # ------------------------------------------------------------------ поток

    def _next_batch(self, last_rowid: int) -> list[dict]:
        with self._priority_lock:
            prio = list(self._priority_paths)
        if prio:
            rows = self._catalog.hash_queue_for_paths(prio, BATCH)
            if rows:
                return rows
        return self._catalog.hash_queue(last_rowid, BATCH)

    def _run(self) -> bool:
        """Один проход хеширования. False — были ошибки (проход прерван)."""
        _lower_priority()
        try:
            total = self._catalog.hash_pending_count()
            if total == 0 or self._stop.is_set():
                return True
            self.stateChanged.emit("running")
            self.progress.emit(0, total, 0.0)
            done = 0
            last_rowid = 0
            t0 = time.monotonic()
            with ThreadPoolExecutor(WORKERS, initializer=_lower_priority) as pool:
                while not self._stop.is_set():
                    # Состояние паузы читаем под _pause_lock: оно пишется из
                    # главного потока через update_pause_state(), поэтому здесь
                    # нет гонки данных с mutable UI-состоянием.
                    with self._pause_lock:
                        paused = self._paused
                    if paused:
                        self.stateChanged.emit("paused")
                        paused_at = time.monotonic()
                        while True:
                            with self._pause_lock:
                                paused = self._paused
                            if not paused or self._stop.is_set():
                                break
                            time.sleep(PAUSE_POLL_S)
                        if self._stop.is_set():
                            break
                        self.stateChanged.emit("running")
                        # время паузы не в счёт: иначе скорость и «осталось» занижаются
                        t0 += time.monotonic() - paused_at
                    rows = self._next_batch(last_rowid)
                    if not rows:
                        break
                    last_rowid = rows[-1]["rid"]
                    results = list(pool.map(self._hash_one_checked, rows))
                    self._catalog.hash_cache_put_many([r for r in results if r])
                    done += len(rows)
                    self.progress.emit(min(done, total), max(total, done), self._rate(done, t0))
            return True
        except Exception:
            logger.exception("hash service failed")
            return False

    def _hash_one_checked(self, row):
        """Проверка отмены перед каждым файлом.

        ``Executor.map`` отдаёт задачи пулу сразу, поэтому без этой проверки
        стоп ждал бы целую пачку (64 файла), а не текущие файлы в работе.
        """
        if self._stop.is_set():
            return None
        return self._hash_one(row)

    # ------------------------------------------------------------------ пауза

    def set_priority_paths(self, paths: list[str]):
        with self._priority_lock:
            self._priority_paths = list(paths or [])

    def set_current_scope(self, scope: str | None):
        with self._priority_lock:
            self._current_scope = scope

    def pause(self):
        self.update_pause_state(True)

    def resume(self):
        self.update_pause_state(False)

    def update_pause_state(self, paused: bool):
        """Обновить состояние паузы из главного потока (БЕЗ гонки данных).

        Вызывается MainWindow каждый раз, когда меняется _scanning_roots или
        searching страницы дубликатов. Поток хеширования читает _paused под
        _pause_lock в _run().
        """
        with self._pause_lock:
            self._paused = bool(paused)

    @staticmethod
    def _rate(done: int, t0: float) -> float:
        # не даём «бесконечной» скорости на первых миллисекундах и
        # не делим на ноль: скорость показывается только после 0.5 с работы
        elapsed = time.monotonic() - t0
        if elapsed < 0.5:
            return 0.0
        return done / elapsed

    @staticmethod
    def _hash_one(row: dict):
        """→ (path, size, mtime, sha256, dhash) или None, если файл не трогаем."""
        path = row["path"]
        try:
            st = os.stat(path)
        except OSError:
            return None  # файл пропал — разберёт следующий скан
        if st.st_size != row["size"] or int(st.st_mtime) != row["mtime"]:
            return None  # файл изменился после скана — хешируем после обновления базы
        dh = None
        if row["need_dhash"]:
            hashes = dhash_file(path)
            # '' — отметка «изображение не читается»: не пытаемся каждый раз заново
            dh = ",".join(hashes) if hashes else ""
        sha = None
        if row["need_sha"]:
            sha = sha256_file(path)
        # блочный хэш — дешёвый отсев для точных дубликатов
        bh = block_hash_file(path)
        if dh is None and sha is None and bh is None:
            return None
        return (path, row["size"], row["mtime"], sha, dh, bh)
