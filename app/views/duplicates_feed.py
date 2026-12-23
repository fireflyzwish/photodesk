"""Group feed rendering helpers for the duplicates page."""

from __future__ import annotations

import os
from collections import Counter

from PySide6.QtCore import Qt

from app.duplicates_util import plural_files as _plural_files
from app.i18n import t
from app.models import ROW_PHOTO, PhotoListModel

_ROLE_PATH = int(Qt.ItemDataRole.UserRole)


class DuplicatesFeedMixin:
        def _group_feed(
            self, paths: list[str], similar: bool
        ) -> tuple[list[dict], dict[int, dict]]:
            ref = self._reference_of(list(paths), similar)
            folders = {
                self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths
            }
            cross_folder = len(folders) > 1

            def sim_pct(p: str) -> float:
                pct = self._pair_pct(ref, p) if similar else None
                return 100.0 if pct is None else pct

            def note_of(p: str) -> str:
                if p == ref:
                    return t("ref_short", "эталон")
                if similar:
                    note = f"{sim_pct(p):.0f} %"
                    if self._is_feature_only(ref, p):
                        note += " · " + t("by_features", "по признакам")
                    return note
                return ""

            rows = []
            for p in paths:
                row = self._info.get(p, {})
                rows.append({
                    "path": p,
                    "name": os.path.basename(p),
                    "folder": row.get("folder") or os.path.dirname(p),
                    "size": row.get("size", 0),
                    "mtime": row.get("mtime", 0),
                    "thumb": row.get("thumb"),
                    "width": row.get("width"),
                    "height": row.get("height"),
                    "exif_dt": row.get("exif_dt"),
                    "duration": row.get("duration"),
                    "note": note_of(p),
                    "cross_folder": cross_folder,
                })
            if self._sort == "name":
                # по имени: эталон первым, его папка — первой группой, внутри папок — по имени
                # (направление учитывается); порядок папок стабильный
                ref_folder = self._info.get(ref, {}).get("folder") or os.path.dirname(ref)
                rows.sort(key=lambda ph: ph["name"].lower(), reverse=self._sort_desc)
                rows.sort(key=lambda ph: (0 if ph["folder"] == ref_folder else 1, ph["folder"].lower()))
                rows.sort(key=lambda ph: 0 if ph["path"] == ref else 1)
            else:
                # по дате/размеру: строгий глобальный порядок, без закрепления эталона —
                # самый большой (или новый) файл действительно оказывается первым
                key = (lambda ph: ph["mtime"]) if self._sort == "date" else (lambda ph: ph["size"])
                rows.sort(key=lambda ph: (key(ph), ph["path"]), reverse=self._sort_desc)
            return rows, self._folder_sections(rows)

        def _folder_sections(self, photos: list[dict]) -> dict[int, dict]:
            """Заголовки папок там, где папка меняется (порядок списка не перестраивается)."""
            folders = {ph["folder"] for ph in photos}
            sections: dict[int, dict] = {}
            if len(folders) <= 1:
                return sections
            counts = Counter(ph["folder"] for ph in photos)
            prev = None
            for i, ph in enumerate(photos):
                if ph["folder"] != prev:
                    prev = ph["folder"]
                    sections[i] = {
                        "path": ph["folder"],
                        "name": os.path.basename(ph["folder"]) or ph["folder"],
                        "count": counts[ph["folder"]],
                    }
            return sections

        def _rebuild_feed(self):
            tree = self._active_groups_tree()
            item = tree.currentItem()
            paths = list(item.data(0, _ROLE_PATH)) if item is not None else []
            similar = self._tabs.currentIndex() == 1
            word = t("similar_word_plural", "похожи") if similar else t("identical_word_plural", "идентичны")
            self._update_delete_btn()
            if not paths:
                self._grid.setVisible(False)
                self._members_empty.setVisible(True)
                if self.searching:
                    self._members_empty.setText(
                        t('ui_1197c21d90ed', "Выполняется поиск дубликатов…\nПрогресс и управление задачей — в «Очереди задач».")
                    )
                else:
                    self._members_empty.setText(
                        self._empty_text(self._last_similar_on if similar else self._last_exact_on)
                        if not tree.topLevelItemCount()
                        else t("select_group_left", "Выберите группу слева")
                    )
                self._group_lbl.setText(t('ui_579666be632b', "Файлы выбранной группы"))
                self._group_lbl.setToolTip("")
                self._open_btn.setEnabled(False)
                self._compare_btn.setEnabled(False)
                self._selected_path = None
                return
            name = self._group_folder_label(paths, self._info)
            folders = sorted({
                self._info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths
            })
            if len(folders) > 1:
                common = os.path.commonpath([f for f in folders if f]) or ""
                self._group_lbl.setToolTip(
                    t("folders_prefix", "Папки:") + "\n" + "\n".join(folders)
                    + "\n" + t("common_ancestor", "Общий предок:") + f" {common}"
                )
            else:
                self._group_lbl.setToolTip("")
            ref = self._reference_of(paths, similar)
            self._group_lbl.setText(
                t("group_summary_fmt", "«{name}» — {count} {word} {kind} · эталон: {ref}").format(
                    name=name, count=len(paths), word=_plural_files(len(paths)),
                    kind=word, ref=os.path.basename(ref),
                )
            )
            photos, sections = self._group_feed(paths, similar)
            self._grid_model.setPhotos(photos)
            self._grid_model.setSections(sections)
            self._sync_grid_selection()
            self._grid.setVisible(True)
            self._members_empty.setVisible(False)
            # фокус не переводим: стрелки ↑/↓ должны листать список групп, который
            # пользователь только что выбрал (фокус в сетку — по клику или Tab)
            current = self._grid.currentIndex()
            is_photo = bool(current.isValid()) and current.data(PhotoListModel.RowKindRole) == ROW_PHOTO
            self._open_btn.setEnabled(is_photo)
            self._compare_btn.setEnabled(is_photo)
