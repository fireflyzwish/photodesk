"""Построение Picasa-ленты и статистики — вынесено из MainWindow."""

import os

from app.i18n import get_language, t


def build_folder_feed(catalog, folder, sort, sort_desc, is_supported, exts=None) -> tuple[list, dict]:
    # фильтр по расширениям — в SQL (до выборки), Python-проверка оставлена
    # как страховка для нестандартных имён
    photos = [p for p in catalog.get_photos(folder, sort, sort_desc, exts=exts) if is_supported(p["name"])]
    sections: dict[int, dict] = {}
    for sub in catalog.subfolder_counts(folder):
        start = len(photos)
        sub_photos = [p for p in catalog.get_photos_subtree(sub["path"], sort, sort_desc, exts=exts) if is_supported(p["name"])]
        photos.extend(sub_photos)
        if len(photos) > start:
            sections[start] = {
                "path": sub["path"],
                "name": sub["name"],
                "count": sub["count"],
            }
    return photos, sections


def group_photos(photos: list, catalog) -> tuple[list, dict]:
    groups: dict[str, list] = {}
    for p in photos:
        f = p.get("folder") or os.path.dirname(p["path"])
        groups.setdefault(f, []).append(p)
    order = sorted(groups, key=lambda f: (os.path.basename(f) or f).lower())
    counts = catalog.folder_counts_by_path(order)
    grouped: list = []
    sections: dict[int, dict] = {}
    for f in order:
        sections[len(grouped)] = {
            "path": f,
            "name": os.path.basename(os.path.normpath(f)) or f,
            "count": counts.get(f, 0),
        }
        grouped.extend(groups[f])
    return grouped, sections


def stats_text(photos: list, elapsed: float) -> str:
    n = len(photos)
    folders = {p.get("folder") or os.path.dirname(p["path"]) for p in photos}
    m = len(folders)
    total = sum(p.get("size") or 0 for p in photos)
    pixels = sum((p.get("width") or 0) * (p.get("height") or 0) for p in photos)
    if total >= 1024 ** 3:
        size_s = f"{total / 1024 ** 3:.1f} {t('size_gb', 'ГБ')}"
    else:
        size_s = f"{total / 1024 ** 2:.1f} {t('size_mb', 'МБ')}"
    if pixels >= 1_000_000_000:
        px_s = f"{pixels / 1e9:.1f} {t('pixels_gpix', 'ГПикс')}"
    else:
        px_s = f"{pixels / 1e6:.1f} {t('pixels_mpix', 'МПикс')}"
    folder_word = t('folder_one', 'папке') if m == 1 else t('folder_many', 'папках')
    text = t('stats_template', 'Показано {n} фото в {m} {folders_word} ({elapsed:.3f} {seconds}) {size} ({pixels})').format(
        n=n, m=m, folders_word=folder_word, elapsed=elapsed, seconds=t('seconds_unit', 'с'),
        size=size_s, pixels=px_s,
    )
    return text.replace('.', ',') if get_language() == 'ru' else text


def _plural_folders(n: int) -> str:
    return "папке" if n % 10 == 1 and n % 100 != 11 else "папках"
