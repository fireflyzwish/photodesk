# Сторонние компоненты

PhotoDesk использует следующие библиотеки и модель. Исходный код проекта
распространяется под MIT (см. `LICENSE`), но **бинарные сборки** содержат
компоненты с другими лицензиями — ниже приведены их лицензии и ссылки.

| Компонент | Версия (на момент сборки) | Лицензия |
| --- | --- | --- |
| PySide6 (Qt for Python) | 6.12.1 | LGPLv3 / GPLv3 (Qt); https://doc.qt.io/qtforpython/licenses.html |
| PySide6-Fluent-Widgets (qfluentwidgets) | 1.11.3 | **GPLv3**; https://github.com/zhiyiYo/PyQt-Fluent-Widgets |
| Pillow | 13.0.0 | HPND (historical PIL Software License); https://python-pillow.org |
| NumPy | 2.5.5 | BSD-3-Clause; https://numpy.org |
| hnswlib | 0.8.0 | Apache-2.0; https://github.com/nmslib/hnswlib |
| faiss-cpu | 1.16.0 | MIT; https://github.com/facebookresearch/faiss |
| opencv-python | 5.1.0.95 | Apache-2.0; https://opencv.org |
| onnxruntime | 1.32.0 | MIT; https://github.com/microsoft/onnxruntime |
| huggingface_hub | 2.5.0 | Apache-2.0; https://github.com/huggingface/huggingface_hub |
| PyInstaller | 6.22.3 | GPLv2 + bootloader exception; https://pyinstaller.org |
| DINOv2-small-ONNX (int8) | onnx-community/dinov2-small-ONNX | см. лицензию репозитория модели на Hugging Face |

## Важно для бинарных сборок

`qfluentwidgets` распространяется под **GPLv3**. При сборке AppImage/EXE он
входит в состав одного исполняемого файла, поэтому **распространение бинарника
должно соответствовать GPLv3**:необходимо предоставить исходный код приложения под GPLv3
(или заменить qfluentwidgets на компонент с совместимой лицензией, например
LGPL/MIT). Исходники на GitHub остаются MIT — это не конфликт, пока MIT-код не
распространяется как часть GPLv3-бинарника без соблюдения условий GPLv3.

Модель DINOv2 скачивается во время сборки и не лежит в репозитории; при
публикации Release приложите копию её лицензии из репозитория модели.

## Проверка перед релизом

```bash
.venv/bin/python -m pip show <пакет>   # License / Classifier
```
