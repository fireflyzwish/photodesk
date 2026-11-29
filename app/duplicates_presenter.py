"""Presenter для отрисовки групп дубликатов в DuplicatesPage."""

import os
from functools import lru_cache

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem


@lru_cache(maxsize=1)
def _cross_folder_icon() -> QIcon:
    """Значок «↔» для групп, чьи копии лежат в разных папках."""
    pm = QPixmap(18, 18)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    box = QRectF(1, 1, 16, 16)
    path = QPainterPath()
    path.addRoundedRect(box, 4, 4)
    painter.fillPath(path, QBrush(QColor("#ffc857")))
    painter.setPen(QPen(QColor("#1b1e24"), 1))
    font = painter.font()
    font.setPixelSize(12)
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(box, Qt.AlignmentFlag.AlignCenter, "↔")
    painter.end()
    return QIcon(pm)


class DuplicatesPresenter:
    def __init__(self, page):
        self.page = page

    def rebuild_groups(self):
        page = self.page
        page._checked &= set(page._info)
        self.fill_groups(page._groups_exact, page.exact_groups, similar=False)
        self.fill_groups(page._groups_similar, page.similar_groups, similar=True)
        page._update_views()
        page._rebuild_feed()
        page._update_delete_btn()

    def fill_groups(self, tree: QTreeWidget, groups: list[list[str]], similar: bool):
        from app.duplicates_util import plural_folders
        from app.views.duplicates import _ROLE_PATH, _ROLE_SORT, _GroupItem

        page = self.page
        # выбранная группа после удаления/перехеширования может состоять из
        # других путей: ищем по наибольшему пересечению, а не по точному совпадению
        keep: set[str] = set()
        cur = tree.currentItem()
        old_row = tree.indexFromItem(cur).row() if cur is not None else -1
        if cur is not None:
            keep = set(cur.data(0, _ROLE_PATH) or ())
        scroll = tree.verticalScrollBar().value()
        tree.blockSignals(True)
        tree.setSortingEnabled(False)
        tree.clear()
        scored: list[tuple[float, tuple[str, ...]]] = []
        for group in groups:
            paths = tuple(p for p in group if p in page._info or os.path.exists(p))
            if len(paths) < 2:
                continue
            pct = page._group_similarity_pct(paths) if similar else 100.0
            scored.append((pct if pct is not None else -1.0, paths))
        scored.sort(key=lambda t: (-t[0], -len(t[1])))
        for pct, paths in scored:
            label = page._group_folder_label(paths, page._info)
            shown = f"{pct:.0f} %" if pct is not None and pct >= 0 else "—"
            item = _GroupItem([label, str(len(paths)), shown])
            item.setData(0, _ROLE_PATH, paths)
            item.setData(0, _ROLE_SORT, label.lower())
            item.setData(1, _ROLE_SORT, len(paths))
            item.setData(2, _ROLE_SORT, pct)
            folders = sorted({page._info.get(p, {}).get("folder") or os.path.dirname(p) for p in paths})
            if len(folders) > 1:
                # метка «N папок» и значок прямо в строке: видно, что копии
                # разнесены по папкам, даже если колонка узкая
                item.setText(0, f"{label} · {len(folders)} {plural_folders(len(folders))}")
                item.setIcon(0, _cross_folder_icon())
                item.setForeground(0, QBrush(QColor("#ffc857")))
                item.setToolTip(0, "Папки:\n" + "\n".join(folders))
            else:
                item.setToolTip(0, "\n".join(folders))
            tree.addTopLevelItem(item)
        tree.setSortingEnabled(True)
        sel: QTreeWidgetItem | None = None
        best = 0
        if keep:
            for i in range(tree.topLevelItemCount()):
                cand = tree.topLevelItem(i)
                if cand is None:
                    continue
                overlap = len(keep.intersection(cand.data(0, _ROLE_PATH) or ()))
                if overlap > best:
                    best, sel = overlap, cand
        if sel is None and old_row >= 0:
            # Группа исчезла (например, удалили последний дубликат):
            # остаёмся на той же позиции — там теперь следующая папка.
            # Возврат к первому элементу сбрасывал бы пользователя в начало
            # длинного списка после каждого удаления.
            sel = tree.topLevelItem(min(old_row, max(0, tree.topLevelItemCount() - 1)))
        if sel is None:
            sel = tree.topLevelItem(0)
        if sel is not None:
            tree.setCurrentItem(sel)
        tree.verticalScrollBar().setValue(scroll)
        tree.blockSignals(False)