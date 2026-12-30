"""Семантическая выборка и индексация для поиска дубликатов.

Вынесено из ``DuplicateSearchController``: ``_load_or_compute_semantic``
читает готовые pHash/эмбеддинги из БД и дорежимает отсутствующие (в том числе
устаревшие версии эмбеддинга), а также обслуживает ветку внешнего векторного
пространства DINOv2 (только чтение).

Индексация идёт пулом потоков с пачковой записью в БД (sqlite-соединения
потоко-локальны), с чекпойнтами прогресса и честной обработкой отмены.
"""

from __future__ import annotations

import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import islice

from app.duplicates_util import _exif_dt, _format_eta
from app.hashindex import format_dhash
from app.hashing import dhash_file
from app.imaging import is_video
from app.mixins_base import MixinBase
from app.perceptual import compute_phash
from app.semantic import EMBEDDING_VERSION, compute_embedding, embedding_to_blob

logger = logging.getLogger(__name__)


class DuplicateSearchSemanticMixin(MixinBase):
    def _load_or_compute_semantic(self, scope: str | None, rebuild: bool = False,
                                  space: str = "semantic") -> list[dict]:
        """Загружает семантические записи из БД, вычисляя отсутствующие.

        Возвращает список {path, phash, embedding, exif_dt, mtime}.
        Вычисление выполняется только для файлов, у которых ещё нет строки
        в photo_semantic, и для записей со старой версией алгоритма
        эмбеддинга (emb_ver ниже текущей) — чтобы не повторять тяжёлые
        cv2/PIL операции при каждом запуске поиска.
        """
        if space != "semantic":
            # Внешнее векторное пространство (DINOv2/DINOv3): эмбеддинги уже
            # посчитаны фоновым индексатором, здесь только читаем их.
            from app import onnx_embeddings as ml

            spec = ml.resolve_spec(space)
            if spec is None:
                return []
            try:
                version = ml.model_version(spec=spec)
            except TypeError:
                version = ml.model_version()
            items = self.catalog.get_space_items(spec.space, version, spec.dim)
            phashes = {r["path"]: r["phash"] for r in self.catalog.get_all_semantic_paths()}
            for item in items:
                item["phash"] = phashes.get(item["path"])
                item["exif_dt"] = 0.0
            if scope:
                allowed = {r["path"] for r in self.catalog.get_paths_in_scope(scope)}
                items = [i for i in items if i["path"] in allowed]
            # Большие библиотеки: lazy-путь как для semantic-пространства,
            # чтобы не держать все DINOv2-вектора в памяти (>20k × 232 × 4 ≈ 18 МБ
            # на 20k, ~800 МБ на 900k).
            lazy = len(items) > 20_000
            self._lazy_semantic = lazy
            if lazy:
                self._emb_cache_max = max(self._emb_cache_max, len(items) + 1000)
                # Снимаем вектора — прийдётся по get_space_embedding по мере надобности.
                for item in items:
                    item.pop("embedding", None)
            return items

        # Загружаем только пути с phash (без embedding — экономим память).
        # Для ограниченной области — записи, чей путь входит в её поддерево
        # (раньше здесь загружался пустой список и ВСЯ область пересчитывалась
        # заново при каждом поиске).
        existing_rows = (
            self.catalog.get_all_semantic_paths() if scope is None
            else self.catalog.get_semantic_paths_in_scope(scope)
        )
        existing_paths = {r["path"] for r in existing_rows}

        # Если есть новые файлы без семантики — вычисляем
        if scope:
            rows = self.catalog.get_paths_in_scope(scope)
        else:
            rows = self.catalog.get_all_photo_paths()
        all_photo_paths = {r["path"] for r in rows}

        # missing: файлы без строки в photo_semantic + записи со СТАРОЙ
        # версией алгоритма эмбеддинга — после изменения формата (например,
        # исправления бага mask_ratio) старые векторы обязаны пересчитаться.
        stale = {
            r["path"] for r in existing_rows
            if r.get("emb_ver", 0) < EMBEDDING_VERSION
        }
        missing = (all_photo_paths - existing_paths) | (all_photo_paths & stale)

        if missing:
            missing_list = sorted(missing)
            total_missing = len(missing_list)
            self._emit_phase(
                f"Этап А: индексация {total_missing} файлов "
                f"(уже в кэше {len(all_photo_paths) - total_missing})…"
            )
            # dHash нужен только тем файлам, у которых его ещё нет. Раньше
            # для КАЖДОГО файла делался отдельный SELECT в file_hashes —
            # на 900k фото это были лишние 900k запросов.
            need_dhash = (
                set(missing_list) if rebuild
                else self.catalog.paths_missing_dhash() & set(missing_list)
            )
            # Точные копии по SHA-256 не требуют эмбеддинга: они попадут в
            # результат по pHash. Один запрос вместо compute_embedding на файл.
            sha_by_path = self.catalog.duplicate_sha256_map()
            exact_copies = set(sha_by_path)
            phash_by_sha: dict[str, str | None] = {}

            def compute_one(path: str):
                if is_video(path):
                    # cv2/PIL не читают mp4 как изображение: каждая попытка
                    # давала warning в лог и пустые phash/embedding.
                    phash = emb = None
                    try:
                        exif_dt = float(os.path.getmtime(path))
                    except OSError:
                        exif_dt = 0.0
                else:
                    # pHash считается из IMREAD_GRAYSCALE — это контракт
                    # Exact-групп в интеграционных тестах; подмена на BGR→GRAY
                    # меняет отпечатки на 1–2 бита и ломает группировку.
                    sha = sha_by_path.get(path)
                    if sha is not None and sha in phash_by_sha:
                        phash = phash_by_sha[sha]
                    else:
                        phash = compute_phash(path)
                        if sha is not None:
                            phash_by_sha[sha] = phash
                    # Для точных копий embedding не нужен — их находит pHash.
                    # Большие оригиналы читаем уменьшённо: дескриптору всё
                    # равно нужны 128×128, а полный 50 Мп decode во много раз дороже.
                    reduced = False
                    if path not in exact_copies:
                        try:
                            reduced = os.path.getsize(path) > 4_000_000
                        except OSError:
                            pass
                    emb = None if path in exact_copies else compute_embedding(
                        path, reduced=reduced
                    )
                    exif_dt = _exif_dt(path)
                try:
                    mtime = int(os.path.getmtime(path))
                except OSError:
                    mtime = 0
                emb_blob = embedding_to_blob(emb) if emb is not None else None
                row = (path, phash, emb_blob, exif_dt, mtime)
                hash_item = None
                if path in need_dhash and not is_video(path):
                    try:
                        dhashes = dhash_file(path)
                        if dhashes:
                            try:
                                size_int = int(os.path.getsize(path))
                            except OSError:
                                size_int = 0
                            hash_item = (path, size_int, mtime, None, format_dhash(dhashes))
                    except Exception:
                        logger.debug("dhash failed for %s", path, exc_info=True)
                return row, hash_item

            # Число потоков можно поднять на сетевых дисках (там узкое место I/O)
            # переменной PHOTODESK_INDEX_WORKERS без правки кода.
            try:
                workers = max(2, min(64, int(os.environ.get("PHOTODESK_INDEX_WORKERS", "8"))))
            except ValueError:
                workers = max(2, min(8, (os.cpu_count() or 2)))
            window = workers * 3  # ограничить число futures в памяти
            it = iter(missing_list)
            new_rows: list[tuple] = []
            hash_items: list[tuple] = []
            done = 0
            started = last_emit = time.monotonic()
            smoothed_rate = 0.0

            # OpenCV/PIL освобождают GIL, поэтому потоки дают реальный прирост;
            # результаты собираются в одном потоке и пишутся пачками в БД.
            with ThreadPoolExecutor(max_workers=workers) as pool:
                while True:
                    self._pause.wait()
                    if self._cancel.is_set():
                        break
                    chunk = list(islice(it, window))
                    if not chunk:
                        break
                    futures = {pool.submit(compute_one, p): p for p in chunk}
                    for fut in as_completed(futures):
                        if self._cancel.is_set():
                            break
                        path = futures[fut]
                        try:
                            row, hash_item = fut.result()
                        except Exception:
                            logger.debug("semantic index failed for %s", path, exc_info=True)
                            # Всё равно пишем строку: иначе файл останется
                            # в missing и будет пересчитываться вечно.
                            row, hash_item = (path, None, None, 0.0, 0), None
                        new_rows.append(row)
                        if hash_item is not None:
                            hash_items.append(hash_item)
                        done += 1
                    # Пишем пачкой в одном потоке — соединения sqlite остаются
                    # потоко-локальными, гонок и «database is locked» нет.
                    if new_rows:
                        self.catalog.upsert_semantic(new_rows)
                        new_rows = []
                    if hash_items:
                        self.catalog.hash_cache_put_many(hash_items)
                        hash_items = []
                    now = time.monotonic()
                    if now - last_emit >= 1.0:
                        rate = done / max(0.1, now - started)
                        smoothed_rate = rate if smoothed_rate == 0 else (
                            0.8 * smoothed_rate + 0.2 * rate
                        )
                        # На старте первая пачка холодная и даёт бессмысленно
                        # большой ETA (бывало 112 часов). Пока статистики мало,
                        # показываем скорость без прогноза.
                        speed = f"{smoothed_rate:.0f} файл/с"
                        if done < 100 or time.monotonic() - started < 10:
                            text = f"оценка времени… · {speed}"
                        else:
                            eta = _format_eta(
                                (total_missing - done) / max(0.01, smoothed_rate)
                            )
                            text = f"≈{eta} · {speed}"
                        self._emit_progress(done, total_missing, text)
                        last_emit = now

            # Сохраняем остатки ВСЕГДА (даже при отмене), чтобы уже вычисленные
            # pHash/embedding не терялись и не считались заново.
            if new_rows:
                self.catalog.upsert_semantic(new_rows)
            if hash_items:
                self.catalog.hash_cache_put_many(hash_items)
            self._emit_progress(done, total_missing, "индексация завершена")

        # Перезагружаем только область (с embedding — нужно для этапа Б).
        # Раньше здесь читались ВСЕ эмбеддинги библиотеки и лишь затем
        # отфильтровывались — на 200k фото это сотни МБ лишней памяти.
        # Порог по памяти: 20k × 424 × 4 ≈ 34 МБ — выше переходим на ленивую
        # загрузку, чтобы полный поиск по 900k фото не съел ~1.5 ГБ.
        lazy = len(all_photo_paths) > 20_000
        self._lazy_semantic = lazy
        if lazy:
            # LRU на 4096 при 11 млн случайных пар давал почти 100 % промахов:
            # каждый вопрос — новый SQLite connection с ATTACH sim. Держим
            # все эмбеддинги библиотеки в памяти (~1.5 ГБ на 918k), дальше
            # выборки пар идут по dict без диска.
            self._emb_cache_max = max(self._emb_cache_max, len(all_photo_paths) + 1000)
        if lazy:
            rows = (
                self.catalog.get_semantic_paths_in_scope(scope) if scope is not None
                else self.catalog.get_all_semantic_paths()
            )
            return rows
        if scope is not None:
            return self.catalog.get_semantic_in_scope(scope)
        return self.catalog.get_all_semantic()
