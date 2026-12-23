import hashlib
import logging
import os
import threading
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from app.i18n import t
from app.imaging import is_supported, process_image
from app.paths import _is_under
from app.paths import _norm as _db_norm

logger = logging.getLogger(__name__)

MAX_QUEUED_THUMBS = 300  # ожидающих задач генерации миниатюр, дальше снимаем самые старые


class Worker(QObject):
    folderScanned = Signal(str, dict)
    scanCancelled = Signal(str)
    foldersScanned = Signal(str, int)  # (корень, сколько папок пройдено) — прогресс скана
    photosScanned = Signal(str, list)
    thumbReady = Signal(str, str, int, int, str, int)
    thumbFailed = Signal(str)
    thumbCancelled = Signal(str)  # запрос снят с очереди (переполнение) — не ошибка
    progress = Signal(str)
    _ffmpeg_quiet_done = False

    def __init__(
        self,
        thumbs_dir: str,
        db_path: str | None = None,
        similarity_path: str | None = None,
    ):
        super().__init__()
        self.thumbs_dir = thumbs_dir
        self.db_path = db_path
        self.similarity_path = similarity_path
        self._catalog = None
        # _catalog_obj вызывается и из QThread скана, и из 4 потоков пула:
        # без лока возможно параллельное создание Catalog(...) для одной БД
        self._catalog_lock = threading.Lock()
        self._cancel_scan: set[str] = set()
        self._active_scans: set[str] = set()
        self._shutdown = False
        self._cancel_lock = threading.RLock()
        self._pause_scan = threading.Event()
        self._pause_scan.set()  # not paused by default
        self._pause_lock = threading.Lock()
        os.makedirs(thumbs_dir, exist_ok=True)
        
        # Пул потоков для параллельной генерации миниатюр (утилизирует многоядерность CPU)
        self._pool = ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2))
        # очередь миниатюр: самые новые запросы (видимые карточки) важнее старых
        self._futs: OrderedDict[str, Future] = OrderedDict()
        self._futs_lock = threading.RLock()

    def pause_scan(self):
        """Pause the current scan operation."""
        self._pause_scan.clear()

    def resume_scan(self):
        """Resume the paused scan operation."""
        self._pause_scan.set()

    @property
    def is_paused(self) -> bool:
        return not self._pause_scan.is_set()

    def shutdown(self):
        """Остановить пул потоков и текущие сканы: приложение закрывается.

        ``quit()`` у QThread не прерывает уже выполняющийся слот, поэтому
        активным сканам нужно явно выставить отмену — иначе поток переживёт
        окно, а QThread уничтожится работающим (Qt делает abort).
        """
        self._shutdown = True
        # разбудить поток сканирования, если он стоит на паузе
        self._pause_scan.set()
        with self._cancel_lock:
            self._cancel_scan.update(self._active_scans)
        pool = getattr(self, "_pool", None)
        if pool is not None:
            try:
                with self._futs_lock:
                    futs = list(self._futs.values())
                    self._futs.clear()
                # wait=False оставлял уже выполняющиеся задачи миниатюр
                # работать после закрытия окна: они писали .part-файлы и
                # обновляли каталог. Дожидаемся их с разумным таймаутом.
                if futs:
                    done, not_done = wait_futures(futs, timeout=5.0)
                    if not_done:
                        logger.warning("%d thumb tasks still running at shutdown", len(not_done))
                # wait=True: задачи эмитируют Qt-сигналы, и если пул жив на
                # момент выгрузки QApplication, процесс падает на выходе.
                pool.shutdown(wait=True, cancel_futures=True)
            except Exception:
                logger.debug("pool shutdown failed", exc_info=True)
        self._pool = None

    def _catalog_obj(self):
        # ленивое создание: Catalog открывает соединение на каждый вызов,
        # поэтому безопасно использовать из потока воркера
        if self._catalog is None and self.db_path:
            with self._catalog_lock:
                if self._catalog is None:
                    from app.catalog import Catalog

                    self._catalog = Catalog(
                        Path(self.db_path),
                        similarity_path=(
                            Path(self.similarity_path) if self.similarity_path else None
                        ),
                    )
        return self._catalog

    @Slot(str)
    @Slot(str, bool)
    def scanRoot(self, root: str, full: bool = True):
        """Сканирование корня: full=True — полное, False — быстрое (см. _scan)."""
        self._scan(root, full)

    @Slot(str, bool)
    def scanRootMode(self, root: str, full: bool):
        """Сканирование корня: full=False — быстрое (см. _scan)."""
        self._scan(root, full)

    @Slot(str)
    def cancelScan(self, root: str):
        self.request_cancel(root)

    def request_cancel(self, root: str):
        """Отменить скан без очереди событий воркера.

        Пока ``_scan`` выполняется, цикл событий потока стоит — поставленный
        через ``invokeMethod(QueuedConnection)`` ``cancelScan`` не выполнится,
        пока скан не закончится сам. Поэтому отмену можно ставить из другого
        потока напрямую: здесь только RLock и Event, без Qt-объектов.
        """
        with self._cancel_lock:
            self._cancel_scan.add(os.path.normpath(root))
        # Если скан стоял на паузе, поток заблокирован в _pause_scan.wait():
        # без этого отмена не разбудит его и задача зависнет.
        self._pause_scan.set()

    def _scan(self, root: str, full: bool):
        """Инкрементальное сканирование корня: сверка с БД по (size, mtime).

        Быстрый режим (full=False): у каждой папки сравнивается время её
        изменения с записанным при прошлом скане. Оно меняется, когда в папке
        появляются, исчезают или переименовываются файлы и подпапки. Если оно
        то же — папка и её состав не читаются, берутся данные из БД. Так на
        большой базе проверка стоит одного stat на папку, а не обхода всех
        файлов. Не замечается лишь перезапись файла «на месте» без смены имени —
        её находит полное сканирование (full=True).

        Если корень недоступен (отключён диск, сеть), база не трогается:
        иначе все его папки и превью были бы приняты за удалённые.
        """
        root = os.path.normpath(root)
        with self._cancel_lock:
            self._cancel_scan.discard(root)
            if self._shutdown:
                # приложение закрывается: не начинаем новый скан
                self.scanCancelled.emit(root)
                return
            self._active_scans.add(root)
        cat = self._catalog_obj()

        if not os.path.isdir(root):
            with self._cancel_lock:
                self._active_scans.discard(root)
            self.progress.emit(t("progress_folder_unavailable_fmt", "Папка недоступна, пропуск: {root}").format(root=root))
            self.folderScanned.emit(root, {})
            return

        self.progress.emit(
            t("scanning_full_fmt", "Полное сканирование: {root}").format(root=root)
            if full else t("scanning_fast_fmt", "Сканирование: {root}").format(root=root)
        )
        state: dict = {}
        children: dict = {}
        cnorm = _db_norm if cat is not None else os.path.normpath  # тот же вид путей, что в БД
        if cat is not None:
            if not full:
                state, children = cat.folder_scan_state(root)

        counts: dict[str, int] = {}
        new_state: list[tuple[str, int]] = []
        # Недоступные/пропавшие во время обхода папки нельзя считать удалёнными:
        # иначе prune_missing_folders снесёт их фото из каталога при ошибке прав.
        unreadable: list[str] = []
        total_new = total_upd = total_rem = 0
        visited = skipped = 0
        stack = [root]

        try:
            while stack:
                # Check for pause
                self._pause_scan.wait()
                
                with self._cancel_lock:
                    cancelled = (
                        self._shutdown
                        or os.path.normpath(root) in self._cancel_scan
                    )
                if cancelled:
                    # «Хвост» маркеров: папки, уже синхронизированные до отмены,
                    # обязаны остаться в folder_scan — иначе перезапуск скана
                    # заново перечитает их с диска.
                    if cat is not None and new_state:
                        try:
                            cat.save_folder_scan(new_state)
                            new_state.clear()
                        except Exception:
                            logger.warning("folder_scan flush failed", exc_info=True)
                    self.scanCancelled.emit(root)
                    return
                dirpath = stack.pop()
                folder = os.path.normpath(dirpath)
                try:
                    dir_mtime = os.stat(dirpath).st_mtime_ns
                except OSError:
                    unreadable.append(cnorm(folder))
                    continue  # папка исчезла/недоступна
                key = cnorm(folder)
                visited += 1

                known = state.get(key)
                if known is not None and known[0] == dir_mtime:
                    counts[folder] = known[1]
                    stack.extend(children.get(key, ()))
                    skipped += 1
                else:
                    photos = []
                    subdirs: list[str] = []
                    try:
                        with os.scandir(dirpath) as it:
                            for e in it:
                                name = e.name
                                if name.startswith("."):
                                    continue
                                try:
                                    if e.is_dir(follow_symlinks=False):
                                        subdirs.append(e.path)
                                        continue
                                    if not e.is_file() or not is_supported(name):
                                        continue
                                    st = e.stat()  # на Windows без доп. обращения к диску
                                except OSError:
                                    continue
                                photos.append(
                                    {
                                        "path": os.path.normpath(e.path),
                                        "folder": folder,
                                        "name": name,
                                        "size": st.st_size,
                                        "mtime": int(st.st_mtime),
                                    }
                                )
                    except OSError:
                        unreadable.append(cnorm(folder))
                        continue  # нет доступа — сохраняем прежние записи поддерева
                    counts[folder] = len(photos)
                    if cat is not None:
                        a, u, r = cat.sync_folder(folder, photos)
                        total_new += a
                        total_upd += u
                        total_rem += r
                        # время — то, что прочитано ДО обхода: правка во время
                        # скана будет замечена при следующем
                        new_state.append((folder, dir_mtime))
                    stack.extend(subdirs)

                if visited % 200 == 0:
                    self.foldersScanned.emit(root, visited)
                    self.progress.emit(
                        t("scanning_progress_fmt", "Сканирование: {folder}  ·  папок: {visited}").format(
                            folder=folder, visited=visited
                        )
                        + (
                            t("scanning_unchanged_fmt", " (без изменений: {skipped})").format(skipped=skipped)
                            if skipped else ""
                        )
                    )
                # Инкрементальное сохранение маркеров скана: при сбое или отмене
                # обработанные папки уже записаны и sync_folder, и в folder_scan —
                # перезапуск продолжит с места прерывания, а не начнёт заново.
                if cat is not None and len(new_state) >= 200:
                    cat.save_folder_scan(new_state)
                    new_state.clear()
            counts.setdefault(root, 0)
            if cat is not None:
                if unreadable:
                    try:
                        for f in cat.get_folders():
                            if any(_is_under(f["path"], u) for u in unreadable):
                                counts.setdefault(f["path"], int(f["photo_count"] or 0))
                    except Exception:
                        logger.warning("не удалось сохранить недоступные папки при скане", exc_info=True)
                cat.save_folder_scan(new_state)
                cat.prune_missing_folders(root, counts)
        finally:
            with self._cancel_lock:
                self._active_scans.discard(root)
            # сигнал обязан уйти в ЛЮБОМ случае: главное окно снимает флаг
            # _scanning_roots только по нему, иначе повторный скан этой папки
            # (F5, авто-обновление) молча подавляется до перезапуска
            counts.setdefault(root, 0)
            # сначала запись состава папок в БД, затем сигнал «скан завершён»:
            # к моменту выбора папки дерево/подпапки уже должны существовать
            self.folderScanned.emit(root, counts)
            self.foldersScanned.emit(root, visited)
            if cat is not None and total_new + total_upd + total_rem:
                self.progress.emit(
                    t("scan_summary_fmt", "Готово: +{added} новых, изменено {updated}, удалено {removed}").format(
                        added=total_new, updated=total_upd, removed=total_rem
                    )
                )
            else:
                self.progress.emit(t("done_short", "Готово"))

    @Slot(str)
    @Slot(str, bool)
    def scanFolder(self, folder: str, full: bool = False):
        folder = os.path.normpath(folder)
        if self._shutdown:
            # приложение закрывается — не читаем диск и не трогаем БД
            return
        self.progress.emit(t("reading_folder_fmt", "Чтение папки: {folder}").format(folder=folder))
        photos: list[dict] = []
        try:
            # with-форма закрывает дескриптор итератора (важно на Windows).
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    if entry.name.startswith(".") or not is_supported(entry.name):
                        continue
                    st = entry.stat()
                    photos.append(
                        {
                            "path": os.path.normpath(entry.path),
                            "folder": folder,
                            "name": entry.name,
                            "size": st.st_size,
                            "mtime": int(st.st_mtime),
                        }
                    )
        except OSError as exc:
            # Перечисление не завершилось (сетка отключилась, нет прав).
            # Пустой photos здесь означал бы «все файлы удалены» и вызвал
            # remove_missing_photos() — массовую потерю записей каталога.
            self.progress.emit(
                t("folder_unavailable_unchanged_fmt", "Папка недоступна, каталог не изменён: {folder} ({error})").format(
                    folder=folder, error=exc
                )
            )
            return
        photos.sort(key=lambda p: p["name"].lower())
        # запись в каталог — здесь, в фоновом потоке; UI-поток получает готовый список
        cat = self._catalog_obj()
        if cat is not None:
            try:
                cat.upsert_photos(photos)
                cat.remove_missing_photos(folder, {p["path"] for p in photos})
            except Exception:
                logger.warning("catalog update failed for %s", folder, exc_info=True)
        self.photosScanned.emit(folder, photos)
        self.progress.emit(t("done_short", "Готово"))

    @Slot(str, str, int)
    @Slot(str, str, int, int)
    def makeThumb(self, src: str, dest: str, max_side: int, preview_pct: int = 10):
        """Асинхронный запуск генерации превью в пуле потоков воркера."""
        pool = getattr(self, "_pool", None)
        if pool is None:
            # воркер завершается — пул уже остановлен, не падаем
            try:
                self.thumbFailed.emit(src)
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                pass
            return
        with self._futs_lock:
            fut = self._futs.get(src)
            if fut is not None and not fut.done():
                self._futs.move_to_end(src)  # повторный запрос — тот же файл, но он снова «свежий»
                return
            fut = pool.submit(self._process_thumb_task, src, dest, max_side, preview_pct)
            self._futs[src] = fut
            fut.add_done_callback(lambda f, s=src: self._forget_thumb(s, f))
            self._trim_thumb_queue()

    def _forget_thumb(self, src: str, fut: Future):
        with self._futs_lock:
            if self._futs.get(src) is fut:
                del self._futs[src]

    def _trim_thumb_queue(self):
        """Не больше MAX_QUEUED_THUMBS ожидающих задач: лишние (самые старые) снимаем."""
        with self._futs_lock:
            pending = len(self._futs)
            for src, fut in list(self._futs.items()):
                if pending <= MAX_QUEUED_THUMBS:
                    break
                if fut.cancel():  # уже запущенную задачу не трогаем
                    pending -= 1
                    self._safe_emit(self.thumbCancelled, src)

    def _process_thumb_task(self, src: str, dest: str, max_side: int, preview_pct: int = 10):
        """Внутренняя задача для пула потоков (выполняется параллельно)."""
        try:
            from app.imaging import is_document, is_video
            exif_dt: str | None = ""
            if is_video(src):
                w, h, duration = self._video_thumb(src, dest, max_side, preview_pct)
            elif is_document(src):
                w, h = self._document_thumb(src, dest, max_side)
                duration = 0
            else:
                w, h, exif_dt = process_image(src, dest, max_side)
                duration = 0
        except Exception:
            logger.warning("thumb generation failed: %s", src, exc_info=True)
            self._safe_emit(self.thumbFailed, src)
            return
        self._safe_emit(self.thumbReady, src, dest, w, h, exif_dt or "", duration)

    @staticmethod
    def _video_thumb(src, dest, max_side, preview_pct=10):
        try:
            import cv2
        except ImportError as e:
            raise RuntimeError("OpenCV (cv2) не установлен — генерация превью видео недоступна") from e
        # cv2 уже загрузил свои FFmpeg-библиотеки — гасим их логи (битые файлы).
        # Однократно: дальше suppress_ffmpeg_logs только проверяет кэш путей.
        if not Worker._ffmpeg_quiet_done:
            from app.ffmpeg_quiet import suppress_ffmpeg_logs

            suppress_ffmpeg_logs()
            Worker._ffmpeg_quiet_done = True
        from PIL import Image
        cap = cv2.VideoCapture(src)
        try:
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0)
            frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            duration = max(0, int(frames / fps)) if fps > 0 and frames > 0 else 0
            # кадр на заданном проценте длительности (по умолчанию 10%); 0 — первый кадр.
            # При 100% берём последний кадр (индекс frames - 1).
            if frames > 0 and preview_pct > 0:
                pct = max(1, min(100, int(preview_pct)))
                pos = int(frames * pct / 100.0)
                if pct >= 100:
                    pos = max(0, int(frames) - 1)
                cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = cap.read()
        finally:
            # освобождаем декодер и при исключении, иначе файл/устройство
            # остаётся занятым до сборки мусора
            cap.release()
        if not ok or frame is None:
            raise RuntimeError("no frame")
        frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w = frame.shape[:2]
        orig_w, orig_h = w, h
        im = Image.fromarray(frame)
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        ext = os.path.splitext(dest)[1].lower()
        if ext == ".webp":
            fmt = "WEBP"
            kw = {"quality": 80, "method": 4}
        else:
            fmt = "JPEG"
            kw = {"quality": 86, "optimize": True}
        tmp = f"{dest}.part.{os.getpid()}.{threading.get_ident()}"
        try:
            im.save(tmp, fmt, **kw)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        # В БД уходит разрешение исходного видео (как у process_image для
        # фото), а не размер уменьшенной миниатюры — иначе карточка/свойства
        # показывали бы 256×144 вместо реального кадра.
        return orig_w, orig_h, duration

    @staticmethod
    def _document_thumb(src, dest, max_side):
        from PIL import Image, ImageDraw, ImageFont
        ext = os.path.splitext(src)[1].lower().lstrip(".").upper() or "FILE"
        im = Image.new("RGB", (max_side, max_side), (230, 230, 230))
        draw = ImageDraw.Draw(im)
        text = ext[:6]
        try:
            font = ImageFont.load_default()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            font = None
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((max_side - tw) / 2, (max_side - th) / 2), text, fill=(80, 80, 80), font=font)
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        ext = os.path.splitext(dest)[1].lower()
        if ext == ".webp":
            fmt = "WEBP"
            kw = {"quality": 80, "method": 4}
        else:
            fmt = "JPEG"
            kw = {"quality": 86, "optimize": True}
        tmp = f"{dest}.part.{os.getpid()}.{threading.get_ident()}"
        try:
            im.save(tmp, fmt, **kw)
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return max_side, max_side

    @staticmethod
    def _safe_emit(signal, *args):
        # при закрытии окна QObject может быть удалён до последней задачи
        # в очереди — эмиссия от мёртвого объекта бросает RuntimeError
        try:
            signal.emit(*args)
        except RuntimeError:
            pass


def thumb_dest_for(thumbs_dir: str, path: str, mtime: int, max_side: int = 256, preview_pct: int | None = None) -> str:
    if preview_pct is None:
        key = hashlib.sha1(f"{path}|{mtime}|{max_side}".encode("utf-8", "ignore")).hexdigest()[:24]
    else:
        key = hashlib.sha1(f"{path}|{mtime}|{max_side}|vp{preview_pct}".encode("utf-8", "ignore")).hexdigest()[:24]
    return os.path.join(thumbs_dir, f"{key}.webp")
