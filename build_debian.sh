#!/usr/bin/env bash
set -e

# Build PhotoDesk for Debian/Ubuntu (one-folder executable)
# Usage: ./build_debian.sh

cd "$(dirname "$0")"

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
pip install pyinstaller

python -m PyInstaller --noconfirm --clean --onedir --windowed \
  --name PhotoDesk \
  --icon app_icon.ico \
  main.py

echo "Build complete: dist/PhotoDesk/PhotoDesk"