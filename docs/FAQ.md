# PhotoDesk FAQ

Answers to the questions that come up most often. For setup and building,
see the [README](../README.md); for releasing, see [RELEASE.md](RELEASE.md).

## Data and safety

**Where is my data stored?**
Everything lives in one data directory: `~/.photodesk`, or `$PHOTODESK_HOME`
when that variable is set. Inside it:

- `catalog.db` — the library itself: folders, photo records, tags, ratings;
- `similarity.db` — caches for duplicate search (perceptual hashes, DINOv2/DINOv3
  embeddings); it can always be rebuilt;
- `backups/` — automatic database backups;
- thumbnail cache and `photodesk.log` (logs for troubleshooting).

**Will PhotoDesk ever modify my original files?**
No. Tagging, rating and duplicate search only write to the databases; the
original photos and videos are never touched. Files are moved or deleted only
when you explicitly ask for it (and deletions go to the system recycle bin
where the platform provides one).

**Is my library backed up?**
PhotoDesk makes automatic backups of `catalog.db` and `similarity.db`
periodically (roughly daily, the last 10 are kept) into `<data dir>/backups/`.
You can also create one manually: *Сервис → Инструменты → Создать бэкап БД
сейчас*, and restore with *Восстановить из бэкапа…* (a restart is required
after restoring).

**How do I start over with an empty library?**
Close PhotoDesk, move the `catalog.db` file out of the data directory (keep a
copy!) and start the app again — it will recreate an empty database. Tags and
ratings live only in the database, so this removes them; the photo files on
disk are untouched.

## Files and formats

**Which formats are supported?**

- Images: `.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.gif`, `.tif`, `.tiff`;
- Video: `.mp4`, `.avi`, `.mkv`, `.mov`, `.wmv`, `.flv`.
- Documents (`.pdf`, `.doc(x)`, `.xls(x)`, `.ppt(x)`, `.odt`, `.ods`, `.odp`,
  `.txt`, `.rtf`) are not supported and are not scanned or shown.

**Why is my AVIF file not shown?**
AVIF is not supported: Qt (PySide6) cannot decode it into a `QPixmap`, and
converting on every display would make the grid slow. This is a known,
deliberate limitation.

**The first scan did not pick up everything. What now?**
Only the folders you added as library roots are scanned, and only supported
extensions are indexed. Use the folder context menu →
*«Обновить базу папки»* to refresh a folder, or
*Сервис → Инструменты → Менеджер папок…* to manage scan modes.

## Duplicates and neural search

**How does duplicate search work?**
Two modes on the duplicates page. The *«Точные»* tab compares SHA-256 content
hashes — this finds 100% identical files. The *«Похожие»* tab is staged:
perceptual hashes (dHash) propose candidate pairs, DINOv2/DINOv3 embeddings rank
them, and the ORB keypoint pass (needs OpenCV) can confirm softer matches
like crops. Results stay in the duplicates page until you delete something
there; the cache can be reset from *Сервис → Настройки…* →
*«Сбросить результаты поиска дубликатов…»*.

**Do I need the DINOv2/DINOv3 models?**
Only for the semantic part of similar-photo search. Without them the app works;
exact duplicates and dHash candidates still function. To enable them:

```bash
python tools/download_model.py   # downloads the ONNX models (~24 MB + ~22 MB)
```

then open *Сервис → Настройки…*, choose DINOv2 or DINOv3 in *«Признаки изображений»*,
and run *«Нейро-поиск (DINOv2/DINOv3)» → «Перестроить ML-индекс»* (or wait for
background indexing).

**Indexing failed for some files — where can I see why?**
*Сервис → Инструменты → Ошибки ML-индексации…* lists every file that could not
be turned into a vector, with the reason.

## Performance

**How large a library can it handle?**
It is designed for libraries up to a few million photos. The similar-photo
search caps the number of verified ANN pairs to keep memory bounded —
`run.sh` raises this budget via `PHOTODESK_ANN_MAX_PAIRS`. Beyond ~3M files the
database itself may become the bottleneck (sharding is a planned option, see
`docs/V7-BACKLOG.md`).

**Thumbnails are missing or slow.**
They are generated lazily in the background; the first view of a folder is the
slowest one. If the cache grew too large, use *Сервис → Инструменты → Очистить
кэш миниатюр…* or *Сжать старые миниатюры (WebP)*.

**Search shows fewer results than I expect.**
The library-wide search is limited to 5000 results; the status line says when
not everything is shown. Narrow the query or search within a folder.

## Configuration and troubleshooting

**Where are the settings?**
In `photodesk.ini` next to the executable (or the project root when running
from source); on first run they are migrated from the old `~/.config/PhotoDesk`
location. `PHOTODESK_CONFIG` overrides the file path; `photodesk.ini.example`
is a commented template.

**Something looks broken — where do I look first?**
`<data dir>/photodesk.log`. Attach it when reporting an issue, together with
what you did and what you expected.

**Can I run two instances on one library?**
Better not: two processes writing to the same SQLite database can conflict.
Close the first instance before starting another.

## Licensing and contributing

**What license is PhotoDesk under?**
GPL-3.0-or-later. This matches the UI dependency `qfluentwidgets` (GPLv3), so
source and binary bundles stay consistent. Third-party components and the
DINOv2/DINOv3 model licenses are listed in [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).

**How do I report a problem?**
Open a GitHub issue with the steps to reproduce, your OS, how you installed
PhotoDesk (AppImage / source / Windows exe) and the tail of `photodesk.log`.
