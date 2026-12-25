import logging
import os

from PySide6.QtCore import (
    QAbstractListModel,
    QMimeData,
    QModelIndex,
    QObject,
    QRunnable,
    Qt,
    QThreadPool,
    QUrl,
    Signal,
)
from PySide6.QtGui import QPixmap

from app.config import as_bool, settings
from app.imaging import format_exif_dt, human_size, mtime_str
from app.paths import _norm
from app.thumbnail_cache import DEFAULT_BUDGET_MB, ThumbnailManager

logger = logging.getLogger(__name__)

# Лимит памяти под кэш миниатюр в байтах (150 МБ)
MAX_PIXMAP_MEMORY_BYTES = 150 * 1024 * 1024

# сколько раз за сессию запрашивать эскиз одного файла (после стольких
# неудач карточка остаётся без превью до перезагрузки папки)
MAX_THUMB_ATTEMPTS = 3

# Типы строк модели (лента Picasa): фото, полноширинный заголовок папки,
# пустая строка-разделитель между секциями.
ROW_PHOTO = "photo"
ROW_HEADER = "header"
ROW_SPACER = "spacer"


class PhotoRef(tuple):
    """Лёгкая ссылка на фото (кортеж), с dict-подобным доступом для совместимости."""

    __slots__ = ()

    def __new__(cls, path=None, folder=None, name=None, size=0, mtime=0):
        return super().__new__(cls, (path, folder, name, size, mtime))

    @property
    def path(self):
        return self[0]

    @property
    def folder(self):
        return self[1]

    @property
    def name(self):
        return self[2]

    @property
    def size(self):
        return self[3] if len(self) > 3 else 0

    @property
    def mtime(self):
        return self[4] if len(self) > 4 else 0

    def __getitem__(self, key):
        if isinstance(key, str):
            mapping = {"path": 0, "folder": 1, "name": 2, "size": 3, "mtime": 4}
            if key in mapping:
                idx = mapping[key]
                if idx < len(self):
                    return self[idx]
                return None
        return super().__getitem__(key)

    def get(self, key, default=None):
        try:
            val = self[key]
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            return default
        return default if val is None else val


class _PageFetchSignals(QObject):
    """Мост из потока загрузки страницы в UI-поток модели."""

    done = Signal(int, int, object)  # generation, offset, items | None


class _PageFetchTask(QRunnable):
    def __init__(self, fn, offset: int, limit: int, generation: int, signals: _PageFetchSignals):
        super().__init__()
        self._fn = fn
        self._offset = offset
        self._limit = limit
        self._generation = generation
        self._signals = signals

    def run(self):
        try:
            items = self._fn(self._offset, self._limit)
        except Exception:
            logger.warning("page fetch failed at offset %s", self._offset, exc_info=True)
            items = None
        self._signals.done.emit(self._generation, self._offset, items)


MODES_ALL = ("list", "tree", "tag", "rating")


class PhotoListModel(QAbstractListModel):
    PathRole = int(Qt.ItemDataRole.UserRole) + 1
    MetaRole = int(Qt.ItemDataRole.UserRole) + 2
    PixmapRole = int(Qt.ItemDataRole.UserRole) + 3
    PhotoRole = int(Qt.ItemDataRole.UserRole) + 4
    SectionRole = int(Qt.ItemDataRole.UserRole) + 5  # dict секции для header-строк
    RowKindRole = int(Qt.ItemDataRole.UserRole) + 6  # ROW_PHOTO/HEADER/SPACER
    SpecRole = int(Qt.ItemDataRole.UserRole) + 7  # «1920×1080  2,5 МБ»
    DateRole = int(Qt.ItemDataRole.UserRole) + 8  # метка времени (EXIF или mtime)
    CrossFolderRole = int(Qt.ItemDataRole.UserRole) + 9  # дубль из другой папки
    RatingRole = int(Qt.ItemDataRole.UserRole) + 10      # оценка 1..10 (0 — нет)
    TagsRole = int(Qt.ItemDataRole.UserRole) + 11       # список тегов фото

    thumbRequested = Signal(str, str, int)

    def __init__(self, thumbs_dir: str, thumb_size: int = 256, budget_mb: int | None = None):
        super().__init__()
        self.thumbs_dir = thumbs_dir
        self.thumb_size = thumb_size
        # загруженная часть (страницы) — только то, что реально показано/буфер
        self._photos: list[dict] = []
        # раскладка строк: list[("photo", idx)] | [("header", dict)] | [("spacer",)]
        self._layout: list[tuple] = []
        # секции (заголовки папок) — полный набор
        self._sections: dict[int, dict] = {}
        # каталог для ленивого fetch метаданных (опционально)
        self.catalog = None
        cfg = settings()
        self.show_rating_badges = as_bool(cfg.value("view/show_rating_badges", True), True)
        self.show_tag_chips = as_bool(cfg.value("view/show_tag_chips", True), True)
        # Где показывать метки: набор режимов левой панели. Пустой набор —
        # нигде; старый одиночный ключ scope понимаем как один включённый
        # режим (или все, если было «all»).
        raw_modes = str(cfg.value("view/card_overlay_modes", ""))
        if raw_modes.strip():
            modes = {m.strip() for m in raw_modes.split(",") if m.strip()}
        else:
            legacy = str(cfg.value("view/card_overlay_scope", "all"))
            modes = set(MODES_ALL) if legacy == "all" else {legacy}
        self.overlay_modes = {m for m in modes if m in MODES_ALL}
        self.overlay_size = str(cfg.value("view/card_overlay_size", "large"))
        if self.overlay_size not in ("large", "medium"):
            self.overlay_size = "large"
        # current left-panel mode, reported by MainWindow._set_tree_mode
        self.current_mode = "tree"

        # Источник данных для постраничной подгрузки (DB-backed / keyset).
        # В режиме совместимости хранится готовый список (in-memory), но
        # _all_photos больше не дублируется: источник — один.
        self._source_list: list | None = None
        self._source_fetch = None  # callable (offset, limit) -> list[dict]
        self._source_count: int = 0
        self._loaded: int = 0
        self._page_size: int = 2000

        # Асинхронная догрузка страниц: fetchMore не должен ходить в SQL из
        # UI-потока. Поколение отсекает результаты устаревших запросов.
        self._async_fetch: bool = False
        self._fetch_inflight: bool = False
        self._generation: int = 0
        self._fetch_signals = _PageFetchSignals(self)
        self._fetch_signals.done.connect(self._on_page_fetched)
        self._pool = QThreadPool.globalInstance()

        # Единый кэш миниатюр (T1.2)
        self.thumb_cache = ThumbnailManager(
            budget_mb=DEFAULT_BUDGET_MB if budget_mb is None else budget_mb
        )

        self._pending: set[str] = set()
        # path -> число попыток генерации эскиза (для ограничения повторов)
        self._thumb_attempts: dict[str, int] = {}
        # счётчик dataChanged для профилирования (T3.6)
        self._data_changed_count: int = 0

    # ------------------------------------------------------------------ строки
    def rowCount(self, parent=None) -> int:
        if parent is None:
            parent = QModelIndex()
        if parent.isValid():
            return 0
        return len(self._layout)

    def _kind(self, row: int) -> str:
        if 0 <= row < len(self._layout):
            return self._layout[row][0]
        return ROW_SPACER

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)):
        if not index.isValid() or not (0 <= index.row() < len(self._layout)):
            return None
        entry = self._layout[index.row()]
        kind = entry[0]

        if kind == ROW_SPACER:
            if role == self.RowKindRole:
                return ROW_SPACER
            return None

        if kind == ROW_HEADER:
            section = entry[1]
            if role == self.RowKindRole:
                return ROW_HEADER
            if role == self.SectionRole:
                return section
            if role == int(Qt.ItemDataRole.DisplayRole):
                return section.get("name") or ""
            return None

        # фото
        if entry[1] >= len(self._photos):
            return None
        photo = self._as_photo(self._photos[entry[1]])
        if not isinstance(photo, dict):
            return None
        if role == self.RowKindRole:
            return ROW_PHOTO
        if role == int(Qt.ItemDataRole.DisplayRole):
            return photo["name"]
        if role == self.CrossFolderRole:
            return bool(photo.get("cross_folder"))
        visible = self.current_mode in self.overlay_modes
        if role == self.RatingRole:
            return int(photo.get("rating") or 0) if self.show_rating_badges and visible else 0
        if role == self.TagsRole:
            if not self.show_tag_chips or not visible:
                return []
            raw = photo.get("tags") or ""
            if isinstance(raw, (list, tuple)):
                return [str(x) for x in raw]
            return [x for x in str(raw).split("|") if x]
        if role == self.PathRole:
            return photo["path"]
        if role == self.PhotoRole:
            return photo
        if role == self.MetaRole:
            parts = [human_size(photo["size"])]
            if photo.get("width"):
                parts.append(f"{photo['width']}×{photo['height']}")
            date = format_exif_dt(photo.get("exif_dt")) or mtime_str(photo["mtime"])
            if date:
                parts.append(date)
            return "  ".join(parts)
        if role == self.SpecRole:
            parts = []
            if photo.get("note"):
                parts.append(photo["note"])
            if photo.get("width"):
                parts.append(f"{photo['width']}×{photo['height']}  ·  {human_size(photo['size'])}")
            else:
                parts.append(human_size(photo["size"]))
            if photo.get("duration"):
                m, s = divmod(int(photo["duration"]), 60)
                parts.append(f"{m}:{s:02d}")
            return "  ".join(parts)
        if role == self.DateRole:
            return format_exif_dt(photo.get("exif_dt")) or mtime_str(photo["mtime"])
        if role == self.PixmapRole:
            pm = self.thumb_cache.get(photo["path"], self.thumb_size)
            if pm is not None:
                return pm
            return None
        return None

    def flags(self, index: QModelIndex):
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        kind = self._kind(index.row())
        base = Qt.ItemFlag.ItemIsEnabled
        if kind == ROW_PHOTO:
            return base | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        return base

    # ----------------------------------------------------- перетаскивание (drag)
    def mimeTypes(self) -> list[str]:
        return ["text/uri-list"]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:
        md = QMimeData()
        urls: list[QUrl] = []
        seen: set[str] = set()
        for index in indexes:
            if not index.isValid():
                continue
            if self._kind(index.row()) != ROW_PHOTO:
                continue
            if index.row() >= len(self._layout):
                continue
            entry = self._layout[index.row()]
            if entry[1] >= len(self._photos):
                continue
            photo = self._as_photo(self._photos[entry[1]])
            path = photo["path"] if isinstance(photo, dict) else photo
            if path not in seen:
                seen.add(path)
                urls.append(QUrl.fromLocalFile(path))
        md.setUrls(urls)
        return md

    def supportedDragActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction

    # ------------------------------------------------------ сборка раскладки
    def _find_row(self, path: str) -> int | None:
        """Линейный поиск строки фото по пути (без _photo_row_by_path)."""
        for row, entry in enumerate(self._layout):
            if entry[0] != ROW_PHOTO:
                continue
            if entry[1] >= len(self._photos):
                continue
            photo = self._as_photo(self._photos[entry[1]])
            p = photo["path"] if isinstance(photo, dict) else (photo if isinstance(photo, str) else None)
            if p == path:
                return row
        return None

    @staticmethod
    def _to_ref(photo) -> tuple:
        if isinstance(photo, dict):
            return PhotoRef(
                photo.get("path"),
                photo.get("folder"),
                photo.get("name"),
                photo.get("size", 0),
                photo.get("mtime", 0),
            )
        if isinstance(photo, (tuple, list)):
            vals = list(photo) + [None] * (5 - len(photo))
            return PhotoRef(*vals[:5])
        return PhotoRef(str(photo), None, None, 0, 0)

    def _ref_to_photo(self, ref, catalog=None) -> dict:
        path = ref[0] if isinstance(ref, (tuple, list)) else ref
        if catalog is not None and hasattr(catalog, "get_photo"):
            try:
                got = catalog.get_photo(path)
                if isinstance(got, dict):
                    return dict(got)
            except Exception:
                logger.debug("swallowed exception", exc_info=True)
                pass
        if isinstance(ref, (tuple, list)):
            return {
                "path": ref[0],
                "folder": ref[1],
                "name": ref[2],
                "size": ref[3] if len(ref) > 3 else 0,
                "mtime": ref[4] if len(ref) > 4 else 0,
                "width": None,
                "height": None,
                "thumb": None,
                "exif_dt": None,
                "duration": 0,
            }
        return {"path": str(ref), "folder": None, "name": None, "size": 0, "mtime": 0}

    def _build_layout(self, photos: list, sections: dict) -> list[tuple]:
        if not photos:
            return []
        marks = sorted(
            (pos, s) for pos, s in (sections or {}).items() if 0 <= pos < len(photos)
        )
        if not marks:
            return [(ROW_PHOTO, i) for i in range(len(photos))]
        layout: list[tuple] = []
        for i in range(marks[0][0]):
            layout.append((ROW_PHOTO, i))
        for idx, (pos, section) in enumerate(marks):
            if layout:
                layout.append((ROW_SPACER,))
            layout.append((ROW_HEADER, section))
            end = marks[idx + 1][0] if idx + 1 < len(marks) else len(photos)
            for i in range(pos, end):
                layout.append((ROW_PHOTO, i))
        return layout

    def _set_layout(self, layout: list[tuple], reset: bool = True):
        if reset:
            self.beginResetModel()
        self._layout = layout
        if reset:
            self.endResetModel()

    def _source_total(self) -> int:
        return self._source_count

    def _fetch_source_page(self, offset: int, limit: int) -> list:
        if self._source_list is not None:
            return list(self._source_list[offset:offset + limit])
        if self._source_fetch is not None:
            try:
                return list(self._source_fetch(offset, limit))
            except Exception:
                logger.debug("source fetch failed", exc_info=True)
                return []
        return []

    def setVirtualSource(self, fetch_page, count: int, page_size: int | None = None, async_fetch: bool = False):
        """Подключить внешний источник страниц (DB-backed / keyset-пагинация).

        fetch_page(offset, limit) -> list[dict]. Оригинал в RAM не хранится.
        async_fetch=True — страницы грузятся в пуле потоков, чтобы SQL не
        выполнялся в UI-потоке (папки на 100k+ фото).
        """
        self._source_list = None
        self._source_fetch = fetch_page
        self._source_count = int(count or 0)
        self._async_fetch = bool(async_fetch)
        if page_size:
            self._page_size = page_size
        self._reset_from_source()

    def setPhotos(self, photos, force: bool = False, keep_pixmaps: bool = False):
        self._async_fetch = False
        # Совместимость: если передан callable — трактуем как источник страниц.
        if callable(photos) and not isinstance(photos, (list, tuple)):
            # photos(offset, limit) не даёт count — используем как есть с неизвестным размером
            self._source_list = None
            self._source_fetch = photos
            self._source_count = 0
            self._reset_from_source()
            return
        self._source_list = list(photos or [])
        self._source_fetch = None
        self._source_count = len(self._source_list)
        self._reset_from_source(force=force, keep_pixmaps=keep_pixmaps, photos=photos)

    def _enrich_photo_metadata(self, photos: list[dict]) -> None:
        """Догрузить оценки и теги текущей страницы для значков на карточках."""
        catalog = getattr(self, "catalog", None)
        if catalog is None or not photos:
            return
        paths = [p.get("path") for p in photos if isinstance(p, dict) and p.get("path")]
        if not paths:
            return
        try:
            ratings = catalog.ratings_for_paths(paths)
            tags = catalog.tags_for_paths(paths)
        except Exception:
            logger.debug("failed to enrich card metadata", exc_info=True)
            return
        for photo in photos:
            path = photo.get("path")
            if "rating" not in photo:
                photo["rating"] = ratings.get(path, 0)
            if "tags" not in photo:
                photo["tags"] = "|".join(tags.get(path, []))

    def refresh_metadata(self, paths: list[str] | None = None) -> int:
        """Перечитать оценки и теги у загруженных фото и обновить карточки.

        Нужно после назначения тегов/оценки (в т.ч. из просмотрщика), чтобы
        бейджи на карточках менялись сразу, без перезагрузки всей ленты.
        Возвращает число обновлённых загруженных фото.
        """
        catalog = getattr(self, "catalog", None)
        if catalog is None or not self._photos:
            return 0
        wanted = (
            {_norm(str(p)) for p in paths if p}
            if paths is not None
            else None
        )
        indices: list[int] = []
        query_paths: list[str] = []
        for i, photo in enumerate(self._photos):
            if not isinstance(photo, dict):
                continue
            p = photo.get("path")
            if not p:
                continue
            if wanted is not None and _norm(str(p)) not in wanted:
                continue
            indices.append(i)
            query_paths.append(str(p))
        if not indices:
            return 0
        try:
            ratings = {
                _norm(k): int(v)
                for k, v in catalog.ratings_for_paths(query_paths).items()
            }
            tags = {
                _norm(k): v
                for k, v in catalog.tags_for_paths(query_paths).items()
            }
        except Exception:
            logger.debug("refresh photo metadata failed", exc_info=True)
            return 0
        changed = set(indices)
        for i in indices:
            photo = self._photos[i]
            key = _norm(str(photo.get("path") or ""))
            photo["rating"] = int(ratings.get(key, 0) or 0)
            photo["tags"] = "|".join(tags.get(key, []))
        for row, entry in enumerate(self._layout):
            if entry[0] == ROW_PHOTO and entry[1] in changed:
                idx = self.index(row, 0)
                self._emit_data_changed(idx, idx, [self.RatingRole, self.TagsRole])
        return len(indices)

    def _reset_from_source(self, force: bool = False, keep_pixmaps: bool = False, photos=None):
        # инвалидируем все запросы страниц, начатые до сброса источника
        self._generation += 1
        self._fetch_inflight = False
        total = self._source_count
        page_size = self._page_size if self._page_size and self._page_size > 0 else (total or 1)
        loaded = min(total, page_size) if total > 0 else (len(self._source_list or []) if self._source_list is not None else 0)
        if self._source_list is not None:
            page_items = self._source_list[:loaded]
        elif self._source_fetch is not None:
            page_items = self._fetch_source_page(0, loaded if loaded > 0 else page_size)
            if not self._source_count:
                self._source_count = len(page_items)
                loaded = min(self._source_count, page_size)
                page_items = page_items[:loaded]
        else:
            page_items = []
        page_dicts = [dict(p) if isinstance(p, dict) else self._ref_to_photo(self._to_ref(p), self.catalog) for p in page_items]
        self._enrich_photo_metadata(page_dicts)

        if not force and self._same_identity(page_dicts):
            self._photos = page_dicts
            self._loaded = len(self._photos)
            self._set_layout(self._build_layout(self._photos, self._sections), reset=False)
            if self._photos:
                self._emit_data_changed(
                    self.index(0, 0),
                    self.index(len(self._photos) - 1, 0),
                    [
                        self.MetaRole,
                        self.SpecRole,
                        self.DateRole,
                        self.PixmapRole,
                        self.RatingRole,
                        self.TagsRole,
                        int(Qt.ItemDataRole.DisplayRole),
                    ],
                )
            self._request_missing_thumbs(self._photos)
            return

        self._sections = {} if photos is not None else self._sections
        if photos is not None:
            self._sections = {}
        self.beginResetModel()
        self._photos = page_dicts
        self._loaded = len(self._photos)
        self._layout = [(ROW_PHOTO, i) for i in range(len(self._photos))]

        if not keep_pixmaps:
            self.thumb_cache.clear()
        else:
            # ThumbnailManager не поддерживает выборочное удаление по путям;
            # при keep_pixmaps просто оставляем кэш как есть.
            pass
        self._pending.clear()
        self._thumb_attempts.clear()

        # T1.3: синхронная загрузка первых превью вынесена в асинхронный путь.
        # Планируем отложенную загрузку кэшированных миниатюр через QTimer,
        # чтобы не блокировать UI при setPhotos.
        try:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, lambda photos=list(self._photos[:200]): self._preload_cached_thumbs(photos))
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
        self.endResetModel()
        self._evict()
        self._request_missing_thumbs(self._photos)

    def setSections(self, sections: dict[int, dict]):
        self._sections = dict(sections or {})
        if not self._photos:
            self._set_layout([])
            return
        layout = self._build_layout(self._photos, self._sections)
        self._set_layout(layout)

    def canFetchMore(self, parent=None) -> bool:
        total = self._source_count if self._source_count > 0 else (len(self._source_list) if self._source_list is not None else len(self._photos))
        return self._loaded < total

    def prefetch_next(self):
        """Предзагрузка следующей страницы (T1.5)."""
        if self.canFetchMore():
            self.fetchMore()

    def fetchMore(self, parent=None):
        if not self.canFetchMore():
            return
        if self._async_fetch and self._source_fetch is not None:
            self._start_async_fetch()
            return
        total = self._source_count if self._source_count > 0 else (len(self._source_list) if self._source_list is not None else self._loaded)
        page_size = self._page_size if self._page_size and self._page_size > 0 else (total - self._loaded)
        start = self._loaded
        new_items = self._fetch_source_page(start, page_size)
        if not new_items:
            # fallback: уже всё загружено
            self._loaded = total
            return
        self._append_page_items(new_items, start)

    def _start_async_fetch(self):
        if self._fetch_inflight:
            return
        self._fetch_inflight = True
        offset = self._loaded
        limit = self._page_size if self._page_size > 0 else 500
        self._pool.start(
            _PageFetchTask(self._source_fetch, offset, limit, self._generation, self._fetch_signals)
        )

    def _on_page_fetched(self, generation: int, offset: int, items):
        if generation != self._generation:
            return  # ответ устаревшего запроса
        self._fetch_inflight = False
        if not items:
            # пусто или ошибка: больше не спрашиваем этот источник
            self._source_count = self._loaded
            return
        if offset != self._loaded:
            return
        self._append_page_items(items, offset)

    def _append_page_items(self, new_items, start: int):
        new_dicts = [dict(p) if isinstance(p, dict) else self._ref_to_photo(self._to_ref(p), self.catalog) for p in new_items]
        old_row_count = len(self._layout)
        self._photos.extend(new_dicts)
        self._loaded = len(self._photos)
        tail = self._layout_tail(start, self._loaded, has_prefix=old_row_count > 0)
        if not tail:
            self._request_missing_thumbs(new_dicts)
            return
        self.beginInsertRows(QModelIndex(), old_row_count, old_row_count + len(tail) - 1)
        self._layout.extend(tail)
        self.endInsertRows()
        self._request_missing_thumbs(new_dicts)
        # Следующую страницу НЕ догружаем автоматически: иначе fetchMore
        # зацикливается и вся выборка (100k+) оказывается в RAM. Догрузку
        # инициирует вид (прокрутка к концу) или prefetch_next по запросу.

    def stop_fetching(self):
        """Инвалидировать незавершённые запросы страниц (вызывать при закрытии)."""
        self._generation += 1
        self._fetch_inflight = False

    def _layout_tail(self, start: int, end: int, has_prefix: bool) -> list[tuple]:
        marks = sorted(
            (pos, s) for pos, s in (self._sections or {}).items() if start <= pos < end
        )
        tail: list[tuple] = []
        cur = start
        nonempty = has_prefix
        for pos, section in marks:
            for i in range(cur, pos):
                tail.append((ROW_PHOTO, i))
            cur = pos
            if nonempty:
                tail.append((ROW_SPACER,))
            tail.append((ROW_HEADER, section))
            nonempty = True
        for i in range(cur, end):
            tail.append((ROW_PHOTO, i))
        return tail

    def _same_identity(self, photos: list[dict]) -> bool:
        if len(photos) != len(self._photos):
            return False
        for a, b in zip(self._photos, photos, strict=False):
            if (
                a.get("path") != b.get("path")
                or a.get("size") != b.get("size")
                or a.get("mtime") != b.get("mtime")
            ):
                return False
        return True

    # ------------------------------------------------------------- миниатюры
    def setThumb(self, path: str, thumb_file: str, width: int, height: int, exif_dt: str, duration: int = 0):
        self._pending.discard(path)
        self._thumb_attempts.pop(path, None)
        pm = QPixmap(thumb_file)
        if pm.isNull():
            row = self._find_row(path)
            if row is not None:
                entry = self._layout[row]
                if entry[1] < len(self._photos):
                    self._photos[entry[1]]["thumb"] = None
            return

        # инвалидация старой миниатюры по тому же пути (T1.2)
        self.thumb_cache.bump_version(path)
        self.thumb_cache.put(path, self.thumb_size, pm)

        row = self._find_row(path)
        if row is None:
            return
        entry = self._layout[row]
        if entry[1] >= len(self._photos):
            return
        photo = self._photos[entry[1]]
        if width:
            photo["width"] = width
            photo["height"] = height
        if exif_dt:
            photo["exif_dt"] = exif_dt
        if duration:
            photo["duration"] = duration
        photo["thumb"] = thumb_file
        idx = self.index(row, 0)
        self._emit_data_changed(
            idx,
            idx,
            [
                self.PixmapRole,
                self.MetaRole,
                self.SpecRole,
                self.DateRole,
                int(Qt.ItemDataRole.DisplayRole),
            ],
        )

    def markThumbFailed(self, path: str):
        self._pending.discard(path)

    def markThumbCancelled(self, path: str):
        self._pending.discard(path)
        n = self._thumb_attempts.get(path, 0)
        if n > 0:
            self._thumb_attempts[path] = n - 1

    def retryThumb(self, path: str) -> bool:
        row = self._find_row(path)
        if row is None or self.thumb_cache.get(path, self.thumb_size) is not None:
            return False
        entry = self._layout[row]
        if entry[1] >= len(self._photos):
            return False
        self._request_thumb(self._photos[entry[1]])
        return path in self._pending

    def ensureThumb(self, row: int):
        if not (0 <= row < len(self._layout)):
            return
        entry = self._layout[row]
        if entry[0] != ROW_PHOTO:
            return
        if entry[1] >= len(self._photos):
            return
        photo = self._photos[entry[1]]
        if self.thumb_cache.get(photo["path"], self.thumb_size) is not None:
            return
        self._request_thumb(photo)

    def fallbackToCachedThumb(self, path: str) -> bool:
        row = self._find_row(path)
        if row is None or self.thumb_cache.get(path, self.thumb_size) is not None:
            return False
        entry = self._layout[row]
        if entry[1] >= len(self._photos):
            return False
        photo = self._photos[entry[1]]
        thumb = photo.get("thumb") or ""
        if not thumb or not os.path.exists(thumb):
            return False
        pm = QPixmap(thumb)
        if pm.isNull():
            return False
        self._pending.discard(path)

        self.thumb_cache.put(path, self.thumb_size, pm)

        idx = self.index(row, 0)
        self._emit_data_changed(idx, idx, [self.PixmapRole])
        return True

    def invalidatePhoto(self, path: str, size: int, mtime: int) -> str | None:
        row = self._find_row(path)
        if row is None:
            return None
        entry = self._layout[row]
        if entry[1] >= len(self._photos):
            return None
        photo = self._photos[entry[1]]
        old_thumb = photo.get("thumb")
        photo["size"] = size
        photo["mtime"] = mtime
        photo["width"] = None
        photo["height"] = None
        photo["thumb"] = None

        self.thumb_cache.invalidate(path)

        self._pending.discard(path)
        self._thumb_attempts.pop(path, None)
        idx = self.index(row, 0)
        self._emit_data_changed(
            idx,
            idx,
            [
                self.MetaRole,
                self.SpecRole,
                self.DateRole,
                self.PixmapRole,
                int(Qt.ItemDataRole.DisplayRole),
            ],
        )
        self._request_thumb(photo)
        return old_thumb

    # ------------------------------------------------------------- доступ
    def _as_photo(self, ref):
        if isinstance(ref, dict):
            return ref
        fetched = self._fetch_photo_meta(ref)
        if isinstance(fetched, dict):
            return fetched
        return ref

    def photoAt(self, row: int) -> dict | None:
        if not (0 <= row < len(self._layout)) or self._layout[row][0] != ROW_PHOTO:
            return None
        idx = self._layout[row][1]
        if idx < len(self._photos):
            return self._as_photo(self._photos[idx])
        return None

    def _fetch_photo_meta(self, ref):
        if self.catalog is None:
            return None
        rowid = None
        path = None
        if isinstance(ref, int):
            rowid = ref
        elif isinstance(ref, str):
            path = ref
        elif isinstance(ref, (tuple, list)):
            for item in ref:
                if isinstance(item, int) and rowid is None:
                    rowid = item
                elif isinstance(item, str) and path is None:
                    path = item
        try:
            if hasattr(self.catalog, "get_photo") and path is not None:
                return self.catalog.get_photo(path)
            conn = self.catalog._conn()
            try:
                if path is not None:
                    row = conn.execute("SELECT * FROM photos WHERE path=?", (path,)).fetchone()
                elif rowid is not None:
                    row = conn.execute("SELECT * FROM photos WHERE rowid=?", (rowid,)).fetchone()
                else:
                    row = None
                return dict(row) if row is not None else None
            finally:
                # Исключение при запросе не должно оставлять открытым
                # соединение с ATTACH sim — на большой библиотеке это
                # приводило к «too many open files».
                conn.close()
        except Exception:
            logger.debug("swallowed exception", exc_info=True)
            return None

    def photoMtime(self, path: str) -> int | None:
        row = self._find_row(path)
        if row is None:
            return None
        entry = self._layout[row]
        if entry[1] >= len(self._photos):
            return None
        return int(self._photos[entry[1]].get("mtime") or 0)

    def photoRows(self) -> list[int]:
        return [r for r, e in enumerate(self._layout) if e[0] == ROW_PHOTO]

    def indexOfPath(self, path: str) -> int:
        if self._source_list is not None:
            for pos, item in enumerate(self._source_list):
                p = item.get("path") if isinstance(item, dict) else (item[0] if isinstance(item, (tuple, list)) else item)
                if p == path:
                    return pos
        for pos, photo in enumerate(self._photos):
            p = photo.get("path") if isinstance(photo, dict) else (photo[0] if isinstance(photo, (tuple, list)) else photo)
            if p == path:
                return pos
        return -1

    def sectionAt(self, row: int) -> dict | None:
        if 0 <= row < len(self._layout) and self._layout[row][0] == ROW_HEADER:
            return self._layout[row][1]
        return None

    def section_folder_for_row(self, row: int) -> str | None:
        last = min(row, len(self._layout) - 1)
        for r in range(last, -1, -1):
            if self._layout[r][0] == ROW_HEADER:
                section = self._layout[r][1]
                return section.get("path")
        return None

    def sections(self) -> dict[int, dict]:
        return {
            r: e[1] for r, e in enumerate(self._layout) if e[0] == ROW_HEADER
        }

    def kindAt(self, row: int) -> str:
        return self._kind(row)

    def paths(self) -> list[str]:
        return [p["path"] for p in self._photos if isinstance(p, dict)]

    def photoCount(self) -> int:
        return len(self._photos)

    def totalCount(self) -> int:
        """Сколько всего записей в источнике (для виртуальной модели)."""
        return self._source_count

    def photoList(self) -> list[dict]:
        return self._photos

    def thumbPixmap(self, path: str):
        return self.thumb_cache.get(path, self.thumb_size)

    def _request_thumb(self, photo: dict):
        path = photo["path"]
        if path in self._pending:
            return
        if self._thumb_attempts.get(path, 0) >= MAX_THUMB_ATTEMPTS:
            return
        self._thumb_attempts[path] = self._thumb_attempts.get(path, 0) + 1
        self._pending.add(path)
        self.thumbRequested.emit(path, photo.get("thumb") or "", self.thumb_size)

    def _preload_cached_thumbs(self, photos: list[dict]):
        for photo in (photos or []):
            if not isinstance(photo, dict):
                continue
            path = photo.get("path")
            if not path or self.thumb_cache.get(path, self.thumb_size) is not None:
                continue
            thumb = photo.get("thumb")
            if thumb and os.path.exists(thumb):
                pm = QPixmap(thumb)
                if not pm.isNull():
                    self.thumb_cache.put(path, self.thumb_size, pm)

    def _request_missing_thumbs(self, photos: list[dict]):
        limit = getattr(self, "thumb_cache_limit", 200)
        if not limit or limit <= 0:
            limit = 200
        for photo in (photos or [])[:limit]:
            if not isinstance(photo, dict):
                continue
            if self.thumb_cache.get(photo["path"], self.thumb_size) is None:
                self._request_thumb(photo)

    def request_thumbs(self, photos: list[dict]):
        for photo in (photos or []):
            if photo is None:
                continue
            if not isinstance(photo, dict):
                continue
            if self.thumb_cache.get(photo["path"], self.thumb_size) is None:
                self._request_thumb(photo)

    def _store_pixmap(self, path: str, pm: QPixmap):
        self.thumb_cache.put(path, self.thumb_size, pm)

    def _evict(self):
        self.thumb_cache._evict()

    @property
    def data_changed_count(self) -> int:
        return self._data_changed_count

    def reset_data_changed_counter(self):
        self._data_changed_count = 0

    def _emit_data_changed(self, *args, **kwargs):
        self._data_changed_count += 1
        self.dataChanged.emit(*args, **kwargs)