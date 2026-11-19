import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image


def main():
    tmp = Path(tempfile.mkdtemp(prefix="photodesk-test-"))
    img_dir = tmp / "photos"
    img_dir.mkdir(exist_ok=True)
    for i in range(5):
        Image.new("RGB", (800, 600), (50 + i * 40, 100, 200 - i * 30)).save(
            img_dir / f"test_{i}.jpg"
        )

    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv)

    from app.catalog import Catalog
    from app.imaging import format_exif_dt, human_size, is_image, process_image
    from app.main_window import MainWindow
    from app.workers import Worker, thumb_dest_for

    w = MainWindow(tmp)
    w.show()
    print("MainWindow OK", flush=True)
    print(
        human_size(1234567),
        "|",
        format_exif_dt("2024:07:14 15:18:20"),
        "|",
        is_image("a.jpg"),
        is_image("a.txt"),
        flush=True,
    )

    worker = Worker(str(tmp / "thumbs"))
    dest = thumb_dest_for(str(tmp / "thumbs"), str(img_dir / "test_0.jpg"), 0)
    width, height, exif = process_image(str(img_dir / "test_0.jpg"), dest)
    print(
        f"process_image: {width}x{height} exif={exif} thumb_exists={os.path.exists(dest)}",
        flush=True,
    )

    cat = Catalog(tmp / "catalog.db")
    cat.replace_root_scan(str(img_dir), {str(img_dir): 5})
    cat.upsert_photos(
        [
            {
                "path": str(img_dir / f"test_{i}.jpg"),
                "folder": str(img_dir),
                "name": f"test_{i}.jpg",
                "size": 1000,
                "mtime": 1700000000 + i,
            }
            for i in range(5)
        ]
    )
    photos = cat.get_photos(str(img_dir), "name")
    print(f"catalog photos: {len(photos)} first={photos[0]['name']}", flush=True)
    w.close()
    app.processEvents()
    print("ALL OK", flush=True)


if __name__ == "__main__":
    main()
