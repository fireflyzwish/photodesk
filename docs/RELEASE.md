# Подготовка релиза на GitHub

## 1. Проверки перед пушем

```bash
.venv/bin/python -m ruff check .
QT_QPA_PLATFORM=offscreen PYTHONPATH=. .venv/bin/python -m pytest -q
```

## 2. Чистка рабочей папки

В репозиторий не попадают `.venv/`, `.model-cache/`, кэши, `photodesk.ini`,
`dist/`, `build/`, `AppDir/`, `*.AppImage` (см. `.gitignore`).
Локально можно удалить мусор командой:

```bash
rm -rf .mypy_cache .ruff_cache .pytest_cache _worker_shutdown_data \
       app/__pycache__ app/*/__pycache__ tests/__pycache__ build dist AppDir
```

`PhotoDesk-x86_64.AppImage` оставить — это готовый артефакт для Release.

## 3. Пуш и тег

```bash
git remote add origin <URL>          # если remote ещё не настроен
git push -u origin HEAD
git tag -a v9-final-2 -m "PhotoDesk ver9 final packaging"
git push origin v9-final-2
```

Тег prefixed `v*` автоматически запускает оба workflow:

- `.github/workflows/build-appimage.yml` — AppImage для Debian/Ubuntu;
- `.github/workflows/build-windows.yml` — `PhotoDesk.exe` для Windows.

Готовые файлы лежат в артефактах соответствующих запусков Actions.

## 4. GitHub Release

Создать Release для тега `v9-final-2` и приложить:

- `PhotoDesk-x86_64.AppImage` (собран локально через `tools/build_appimage.sh`);
- `PhotoDesk.exe` из артефакта Windows workflow.

DINOv2-модель (~24 МБ) уже вшита в оба файла, отдельно скачивать не нужно.
