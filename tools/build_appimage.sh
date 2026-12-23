#!/usr/bin/env bash
# Сборка одного переносимого AppImage для Debian/Ubuntu.
# usage: ./tools/build_appimage.sh
set -euo pipefail

cd "$(dirname "$0")/.."

PY="${PY:-python3}"
MODEL_DIR=".model-cache/candidates/dinov2-small-int8"
OUT="PhotoDesk-x86_64.AppImage"
APPDIR="AppDir"

# 1. модель (в репозитории её нет — скачивается при необходимости)
if [ ! -f "$MODEL_DIR/onnx/model_int8.onnx" ] || [ ! -f "$MODEL_DIR/preprocessor_config.json" ]; then
    "$PY" tools/download_model.py
fi

# 2. PyInstaller: one-dir бандл внутри AppDir
"$PY" -m PyInstaller --noconfirm --clean --onedir --windowed \
    --name PhotoDesk --icon app_icon.ico \
    --hidden-import onnxruntime --hidden-import cv2 \
    --hidden-import hnswlib --hidden-import faiss \
    --hidden-import qfluentwidgets \
    --add-data "$MODEL_DIR:.model-cache/candidates/dinov2-small-int8" \
    --add-data "CHANGELOG.md:." \
    main.py

# 3. собираем структуру AppDir
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" \
         "$APPDIR/usr/share/applications" \
         "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp -a dist/PhotoDesk/. "$APPDIR/usr/bin/"

TMP_ICON="$(mktemp --suffix=.png)"
trap 'rm -f "$TMP_ICON"' EXIT
"$PY" - "$TMP_ICON" <<'PY'
import sys
from PIL import Image
Image.open("app_icon.ico").save(sys.argv[1])
PY
cp "$TMP_ICON" "$APPDIR/usr/share/icons/hicolor/256x256/apps/photodesk.png"
cp "$TMP_ICON" "$APPDIR/photodesk.png"
cat > "$APPDIR/PhotoDesk.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=PhotoDesk
Comment=Photo manager
Exec=PhotoDesk
Icon=photodesk
Terminal=false
Categories=Graphics;Photography;
DESKTOP
cp "$APPDIR/PhotoDesk.desktop" "$APPDIR/usr/share/applications/PhotoDesk.desktop"

cat > "$APPDIR/AppRun" <<'RUN'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
# PyInstaller внутри AppImage иногда теряет путь к Qt-плагинам: задаём явно,
# иначе Qt не находит ни wayland, ни xcb и приложение выходит сразу.
PLUGINS="$HERE/usr/bin/_internal/PySide6/Qt/plugins/platforms"
if [ -d "$PLUGINS" ]; then
    export QT_QPA_PLATFORM_PLUGIN_PATH="$PLUGINS"
fi
exec "$HERE/usr/bin/PhotoDesk" "$@"
RUN
chmod +x "$APPDIR/AppRun"

# 4. appimagetool (не хранится в репозитории)
if [ ! -x ./appimagetool ]; then
    curl -fL --retry 3 -A "Mozilla/5.0" -o appimagetool \
        https://github.com/AppImage/AppImageKit/releases/download/continuous/appimagetool-x86_64.AppImage
    chmod +x appimagetool
fi
# На Debian 13 / FUSE3 старый continuous appimagetool падает с
# `Error: no such file or directory` при --appimage-extract-and-run.
# Прямой вызов работает; оставляем extract-and-run только как fallback.
if ! ./appimagetool "$APPDIR" "$OUT"; then
    ./appimagetool --appimage-extract-and-run "$APPDIR" "$OUT"
fi

echo "Готово: $OUT"
