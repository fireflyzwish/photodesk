"""Этап В поиска дубликатов: геометрическая верификация пар.

Вынесено из ``DuplicateSearchController``: ORB + RANSAC подтверждение,
детекция лиц/объектов и бонусы к сходству. Состояние контроллера
(``pair_pct``, ``_cancel``, ``_pause``, чекпойнты) используется через self.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from app.features import FeatureStore
from app.mixins_base import MixinBase
from app.semantic import (
    MAX_SEMANTIC_SIMILARITY,
    detect_faces,
    detect_objects,
    iou,
)

if TYPE_CHECKING:
    from app.duplicate_search import SearchConfig

logger = logging.getLogger(__name__)

FACE_PRIORITY_BOOST = 0.05  # бонус к сходству при совпадении лиц


class DuplicateSearchVerifyMixin(MixinBase):
    def _stage_c_verify(
        self, semantic_pairs: list[tuple[str, str, float]], config: SearchConfig
    ) -> list[tuple[str, str, float, dict]]:
        """Этап В: геометрическая верификация (ORB + RANSAC) + детекция лиц/объектов.

        Для каждой пары с высоким семантическим сходством:
          1. Обнаруживаем лица (Haar) и объекты (контуры)
          2. Проверяем IoU зон интереса — если лица/объекты не пересекаются, отбрасываем
          3. ORB + RANSAC — подтверждаем геометрическое сходство
          4. Бонус к сходству при совпадении лиц

        Возвращает (path_a, path_b, final_score, meta).
        """
        verified: list[tuple[str, str, float, dict]] = []
        total = len(semantic_pairs)

        def add_boost(score: float, boost: float) -> float:
            # Бонус не должен УМЕНЬШАТЬ уже высокое сходство: раньше
            # min(0.95, 1.0 + 0.05) давало 0.95 для почти идентичных кадров.
            return max(score, min(MAX_SEMANTIC_SIMILARITY, score + boost))

        done = 0
        started = last_emit = time.monotonic()

        # Кэш детекций: path -> (faces, objects)
        detect_cache: dict[str, tuple[list, list]] = {}

        def get_detections(path: str):
            if path not in detect_cache:
                faces = detect_faces(path) if config.use_faces else []
                objects = detect_objects(path) if config.use_objects else []
                detect_cache[path] = (faces, objects)
            return detect_cache[path]

        from app.features import default_features_dir

        store = FeatureStore(default_features_dir(self.catalog, self.thumbs_dir))
        meta_cache: dict[str, tuple[int, int]] = {}

        def photo_meta(path: str) -> tuple[int, int]:
            """(size, mtime) файла — ключ дискового кэша ORB-признаков.

            Раньше сюда передавались 0/0: кэш не инвалидировался после правки
            файла и дублировал .npz для той же картинки.
            """
            if path not in meta_cache:
                try:
                    row = self.catalog.get_photo(path) if hasattr(self.catalog, "get_photo") else None
                except Exception:
                    logger.debug("photo meta read failed: %s", path, exc_info=True)
                    row = None
                if row:
                    meta_cache[path] = (int(row.get("size") or 0), int(row.get("mtime") or 0))
                else:
                    meta_cache[path] = (0, 0)
            return meta_cache[path]

        for a, b, sim in semantic_pairs:
            self._pause.wait()
            if self._cancel.is_set():
                break

            meta: dict = {"semantic": sim, "orb_inliers": 0, "face_iou": 0.0, "object_iou": 0.0}
            final_score = sim

            # Детекции
            faces_a, objs_a = get_detections(a)
            faces_b, objs_b = get_detections(b)

            # IoU лиц
            face_iou = 0.0
            if faces_a and faces_b and config.use_faces:
                best_face = 0.0
                for fa in faces_a:
                    for fb in faces_b:
                        best_face = max(best_face, iou(fa, fb))
                face_iou = best_face
                meta["face_iou"] = face_iou
                if face_iou >= config.face_iou_threshold:
                    final_score = add_boost(final_score, FACE_PRIORITY_BOOST)

            # IoU объектов (fallback, если нет лиц)
            obj_iou = 0.0
            if objs_a and objs_b and config.use_objects and face_iou < config.face_iou_threshold:
                best_obj = 0.0
                for oa in objs_a:
                    for ob in objs_b:
                        best_obj = max(best_obj, iou(oa, ob))
                obj_iou = best_obj
                meta["object_iou"] = obj_iou
                if obj_iou >= config.face_iou_threshold:
                    final_score = add_boost(final_score, FACE_PRIORITY_BOOST * 0.5)

            # Если есть лица/объекты, но они не пересекаются — ложное срабатывание
            has_faces_or_objects = bool(faces_a or faces_b or objs_a or objs_b)
            if has_faces_or_objects and face_iou < config.face_iou_threshold and obj_iou < config.face_iou_threshold:
                # Фон похож, но главные объекты разные — отбрасываем
                done += 1
                if time.monotonic() - last_emit >= 0.5:
                    last_emit = time.monotonic()
                    self._emit_progress(
                        done, total, self._progress_text(done, total, started, "отсев ложных")
                    )
                continue

            # ORB + RANSAC верификация
            try:
                sa, ma = photo_meta(a)
                sb, mb = photo_meta(b)
                if not store.prepare(a, sa, ma) or not store.prepare(b, sb, mb):
                    # Не удалось подготовить признаки — полагаемся на семантику + IoU
                    if final_score >= config.semantic_threshold:
                        verified.append((a, b, final_score, meta))
                        # оценка обязательна: без неё пара не попадёт в
                        # pair_pct, не сохранится в кэш и не будет
                        # фильтроваться ползунком
                        self.pair_pct[(a, b)] = final_score
                        self.pair_pct[(b, a)] = final_score
                    done += 1
                    continue
                inl = store.match_pair(a, b)
                meta["orb_inliers"] = inl
                if inl >= config.orb_min_inliers:
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score
                elif final_score >= 0.95 and (face_iou >= config.face_iou_threshold or obj_iou >= config.face_iou_threshold):
                    # Очень высокая семантика + совпадение объектов — принимаем без ORB
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score
            except Exception:
                logger.debug("ORB verification failed for %s, %s", a, b, exc_info=True)
                if final_score >= config.semantic_threshold:
                    verified.append((a, b, final_score, meta))
                    self.pair_pct[(a, b)] = final_score
                    self.pair_pct[(b, a)] = final_score

            done += 1
            if time.monotonic() - last_emit >= 0.5:
                last_emit = time.monotonic()
                self._emit_progress(
                    done, total, self._progress_text(done, total, started, "верификация")
                )
                self._checkpoint(verified)

        self._emit_progress(done, total, f"верифицировано: {len(verified)}")
        logger.info("Этап В: %d/%d пар прошли верификацию", len(verified), total)
        return verified
