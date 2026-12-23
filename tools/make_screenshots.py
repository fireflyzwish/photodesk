#!/usr/bin/env python3
"""Generate documentation screenshots from synthetic, license-free images.

Usage (from the project root):
    QT_QPA_PLATFORM=offscreen python tools/make_screenshots.py

The script writes docs/screenshots/*.png. It never touches the user's real
PhotoDesk database or settings: a temporary PHOTODESK_HOME and PHOTODESK_CONFIG
are created before importing the application.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Fixed neutral path: screenshots show this path in the EXIF panel, so it must
# not contain a local username or sandbox directory.
WORK = Path("/tmp/photodesk-screenshots-demo")
shutil.rmtree(WORK, ignore_errors=True)
WORK.mkdir(parents=True, exist_ok=True)
os.environ["PHOTODESK_HOME"] = str(WORK / "data")
os.environ["PHOTODESK_CONFIG"] = str(WORK / "photodesk.ini")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app import theme  # noqa: E402
from app.catalog import Catalog  # noqa: E402
from app.main_window import MainWindow  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from qfluentwidgets import Theme as FluentTheme  # noqa: E402
from qfluentwidgets import setTheme as setFluentTheme

OUT = ROOT / "docs" / "screenshots"
OUT.mkdir(parents=True, exist_ok=True)


def make_photo(path: Path, number: int, palette: tuple[tuple[int, int, int], tuple[int, int, int]]):
    """A neutral synthetic scene: gradient sky, ground and a large sun."""
    w, h = 480, 320
    image = Image.new("RGB", (w, h))
    pixels = image.load()
    for y in range(h):
        t = y / max(1, h - 1)
        color = tuple(int(a * (1 - t) + b * t) for a, b in zip(*palette, strict=False))
        for x in range(w):
            pixels[x, y] = color
    draw = ImageDraw.Draw(image)
    sun_x = 70 + (number * 37) % 320
    draw.ellipse((sun_x, 40, sun_x + 90, 130), fill=(255, 232, 150))
    draw.polygon([(0, h), (0, 210), (130, 130), (250, 230), (360, 150), (w, 240), (w, h)],
                 fill=(40, 70, 65))
    draw.rectangle((12, 12, 180, 42), fill=(18, 22, 28))
    draw.text((20, 19), f"SAMPLE {number:02d}", fill=(240, 244, 250))
    image.save(path, "JPEG", quality=92)


def build_library():
    root = WORK / "library"
    folders = ["coast", "city", "archive"]
    for folder in folders:
        (root / folder).mkdir(parents=True, exist_ok=True)
    palettes = [
        ((120, 190, 235), (245, 220, 180)),
        ((90, 120, 190), (220, 170, 150)),
        ((135, 200, 175), (245, 235, 205)),
        ((180, 140, 210), (240, 210, 225)),
    ]
    photos = []
    for number in range(1, 13):
        folder = folders[(number - 1) % len(folders)]
        path = root / folder / f"sample_{number:02d}.jpg"
        make_photo(path, number, palettes[(number - 1) % len(palettes)])
        photos.append(path)
    # One exact copy for the duplicate-search screenshot.
    copy_source = root / "coast" / "sample_01.jpg"
    copy_path = root / "archive" / "sample_01_copy.jpg"
    copy_path.write_bytes(copy_source.read_bytes())
    photos.append(copy_path)
    return root, photos


def fill_catalog(catalog: Catalog, root: Path, photos: list[Path]):
    catalog.add_root(str(root))
    rows = []
    for path in photos:
        stat = path.stat()
        rows.append({
            "path": str(path),
            "folder": str(path.parent),
            "name": path.name,
            "size": stat.st_size,
            "mtime": int(stat.st_mtime),
        })
    catalog.upsert_photos(rows)
    # Small neutral tags and ratings to show card badges in the screenshot.
    catalog.add_tag("coast")
    catalog.add_tag("city")
    catalog.add_tag("archive")
    for idx, row in enumerate(rows):
        catalog.apply_tags([row["path"]], add=(("coast", "city", "archive")[idx % 3],))
        if idx % 2 == 0:
            catalog.set_rating(row["path"], 6 + (idx % 4))


def wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.05)
    return False


def grab(widget, name: str):
    QApplication.processEvents()
    path = OUT / name
    assert widget.grab().save(str(path)), f"cannot save {path}"
    print(f"saved {path.relative_to(ROOT)}")


def main():
    app = QApplication([])
    theme.set_theme("dark")
    setFluentTheme(FluentTheme.DARK)
    app.setStyleSheet(theme.build_qss())
    root, photos = build_library()
    catalog = Catalog(Path(os.environ["PHOTODESK_HOME"]) / "catalog.db")
    fill_catalog(catalog, root, photos)

    window = MainWindow(Path(os.environ["PHOTODESK_HOME"]))
    window.resize(1280, 800)
    #startup-страница игнорирует авто-выбор папки; генератор эмулирует
    # намеренную навигацию пользователя, чтобы показать библиотеку.
    window._start_page_active = False
    window._user_navigated = True
    window._on_folder_selected(str(root))
    wait_until(lambda: window.model.photoCount() >= len(photos), timeout=15.0)
    for photo in window.model.photoList():
        original = Path(photo["path"])
        if original.exists():
            window.model.setThumb(photo["path"], str(original), 480, 320, "", 0)
    # Пересчёт кэша sizeHint раскладки после загрузки метаданных/превью.
    window.model.layoutChanged.emit()
    window.grid.doItemsLayout()
    window.grid.viewport().update()
    QApplication.processEvents()
    grab(window, "01-library.png")

    first_row = window.model.photoRows()[0]
    window._open_photo(first_row)
    wait_until(lambda: window.pages.currentWidget() is window.photo_page, timeout=10.0)
    wait_until(lambda: window.photo_page.strip.count() > 0, timeout=10.0)
    grab(window, "02-photo-viewer.png")

    window._open_duplicates()
    dup = window._dup_page
    assert dup is not None
    # Seed a realistic cached search result instead of waiting for CPU-heavy
    # hash/semantic passes. All paths point to synthetic images above.
    group = [str(root / "coast" / "sample_01.jpg"),
             str(root / "archive" / "sample_01_copy.jpg")]
    dup.exact_groups = [group]
    dup.similar_groups = [group]
    dup._all_similar = [group]
    dup._searched_once = True
    dup._info = {
        path: {
            "path": path,
            "folder": str(Path(path).parent),
            "name": Path(path).name,
            "size": Path(path).stat().st_size,
            "mtime": int(Path(path).stat().st_mtime),
            "width": 480,
            "height": 320,
        }
        for path in group
    }
    # Pair-keyed scores used by the current duplicate presenter.
    dup._cache_scores = {(group[0], group[1]): 100.0}
    dup._recluster()
    dup._rebuild_groups()
    dup._update_views()
    if dup._groups_exact.topLevelItemCount():
        dup._groups_exact.setCurrentItem(dup._groups_exact.topLevelItem(0))
    dup.applyTheme()
    QApplication.processEvents()
    grab(window, "03-duplicates.png")

    window.close()
    QApplication.processEvents()


if __name__ == "__main__":
    main()
