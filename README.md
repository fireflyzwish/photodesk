# PhotoDesk 0.9

Photo manager for Debian/Ubuntu: tagging, 1–10 star ratings, file-type
filtering, photo editing, video playback and duplicate search (exact copies
plus visually similar images with DINOv2).

Licensed under the [MIT license](LICENSE). Binary bundles include third-party
components — see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) (notably
`qfluentwidgets` is GPLv3, so distributing the binary requires GPLv3
compliance).

## Run from source

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# optional: OpenCV for the ORB feature pass of similar-photo search
pip install -r requirements-cv.txt
# dev tools
pip install -r requirements-dev.txt
python main.py
```

For the working ver9 build use `./run_ver9.sh`: it sets
`PHOTODESK_ANN_MAX_PAIRS=40000000` and launches `main.py` from this directory.
The default startup page is empty; enable `view/startup_page=last_folder` in
Настройки → Вид to reopen the last folder. Ratings and tags are stored only in
`catalog.db`, never written into image files. Indexing issues are available in
Сервис → Инструменты → Ошибки ML-индексации… (table `ml_errors`).

## Build on Debian/Ubuntu

Install system libraries once:

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip libgl1 libglib2.0-0 libxcb-cursor0
```

To get a single portable file (`PhotoDesk-x86_64.AppImage`):

```bash
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt -r requirements-cv.txt
python3 -m pip install pyinstaller huggingface_hub Pillow
chmod +x tools/build_appimage.sh
./tools/build_appimage.sh
```

The DINOv2 model (~24 МБ) is downloaded automatically to `.model-cache`
and embedded into the AppImage; search still works without it (graceful
degradation). `run_ver9.sh` remains the fastest way to run from source.

## Build for Windows

A ready-to-use GitHub Actions workflow builds `PhotoDesk.exe` on a Windows
runner: `.github/workflows/build-windows.yml`. Push a `v*` tag or run the
workflow manually, then download the `PhotoDesk-windows` artifact. Local
cross-compilation from Linux is not supported by PyInstaller; Wine is not
a reliable substitute. The Windows exe bundles the DINOv2 model too.

## Architecture

`MainWindow` — composition root + Qt event-обработчики (~1.4k строк). Логика
разнесена по миксинам и отдельным модулям:

- `app/coordinators_background.py` — скан, хеширование, бэкап, очередь задач.
- `app/coordinators_maintenance.py` — обслуживание БД/кэша, фоновые работы меню.
- `app/coordinators_library.py` — папка/тег/сортировка/поиск (через `AppState`).
- `app/coordinators_ui.py` — построение меню/UI и event-обработчики.
- `app/ui/task_queue.py`, `app/ui/settings_dialog.py`, `app/ui/context_menus.py` — UI-компоненты.
- `app/app_state.py` — единое хранилище состояния; старые поля `MainWindow` — property-прокси.

- `app/catalog.py` — `Catalog` facade over repository mixins (`app/repositories/`).
- `app/paths.py` — canonical path helpers (`_norm`, `_is_under`, `_like_prefix`).
- `app/scan_controller.py` — background scan scheduling.
- `app/duplicates_controller.py` + `app/duplicates_presenter.py` — duplicate search logic and rendering.
- `app/views/video_player.py` — reusable video playback component.
- `app/models.py` — `PhotoListModel` with LRU thumbnail cache (150 MB).
- `app/workers.py` — background scanning and thumbnail generation.
- `app/hashservice.py` — background hashing (SHA-256 + dHash).

## Tests

```bash
QT_QPA_PLATFORM=offscreen PYTHONPATH=. .venv/bin/pytest -q
```

- `tests/test_unit_*.py` — native pytest unit tests (paths, hashing, lsh, move_photos, edits, sections,
  duplicates UI, scale fixes, small tasks).
- `tests/test_scripts.py` — runs the legacy integration scripts as subprocesses.
- Все тесты проходят: 273 passed, 3 skipped на версии v9-final.

## Type checking

```bash
mypy app
```

Остаются предупреждения двух видов: сигнатуры переопределённых методов Qt (PySide6 типизирует их
иначе) и типовые несоответствия без влияния на поведение. Новых ошибок не допускаем.

## Linting

```bash
ruff check .
```

## Notes
- File reveal uses `xdg-open` (QDesktopServices).
- Documents open via the system default application.
- Default data directory follows the application's working directory (`~/.photodesk`); override with `PHOTODESK_HOME`.
- OpenCV (`opencv-python`) is optional: without it the app works, but the second pass of similar-photo search (ORB features) is disabled.
- Настройки хранятся в `photodesk.ini` рядом с исполняемым файлом (или корнем проекта при запуске из исходников); при первом запуске переносятся из старого расположения `~/.config/PhotoDesk`. Начните с `photodesk.ini.example` — этот файл не содержит локальных путей.
- The shipped `.desktop` file expects a `photodesk` launcher in `PATH`; adjust the `Exec=` line for a custom install location.
- `run_ver9.sh` inherits display settings from the caller; set `QT_QPA_PLATFORM`/`DISPLAY` yourself when running over SSH or in an unusual session.
- Logging is written to `$PHOTODESK_HOME/photodesk.log`.
- Поиск дубликатов «Похожие»: dHash принимает пары от 89 % схожести (≤ 7 бит). Более мягкие совпадения
  (обрезки, кадрирование) — только при подтверждении ключевыми точками ORB (нужен OpenCV, область до 30 000 фото).
- Дерево папок ленивое: дети папки создаются при раскрытии стрелкой; клик по имени только выбирает папку.
- Поиск по библиотеке ограничен 5000 результатами; в статусе видно, если показаны не все.
- Сортировка папок «по дате»: дата создания там, где её отдаёт ОС (Windows, macOS), иначе дата изменения.