# Сторонние компоненты

PhotoDesk использует следующие библиотеки и модель. Исходный код проекта
распространяется под **GNU GPL v3 or later** (см. `LICENSE`), что согласует его
с лицензией `qfluentwidgets` (GPLv3), используемого в UI. Ниже приведены
лицензии и ссылки на сторонние компоненты.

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
| DINOv2-small-ONNX (int8) | onnx-community/dinov2-small-ONNX | Apache-2.0 (базовая модель `facebook/dinov2-small`); https://huggingface.co/facebook/dinov2-small |
| DINOv3 ViT-S/16-ONNX (quantized) | onnx-community/dinov3-vits16-pretrain-lvd1689m-ONNX | DINOv3 License (Meta; базовая модель `facebook/dinov3-vits16-pretrain-lvd1689m`); https://ai.meta.com/resources/models-and-libraries/dinov3-license |

## Важно для бинарных сборок

`qfluentwidgets` распространяется под **GPLv3** и входит в AppImage/EXE.
Поэтому проект и его бинарные сборки распространяются под **GPL-3.0-or-later**;
исходники доступны в этом репозитории. Это убирает конфликт между лицензией
исходников и лицензией UI-зависимости.

Модели DINOv2-small и DINOv3 ViT-S/16 скачиваются во время сборки и не лежат
в репозитории. Базовая модель `facebook/dinov2-small` имеет лицензию
**Apache-2.0**; модель DINOv3 распространяется по **DINOv3 License** (Meta) —
при публикации Release сохраните копии лицензий моделей вместе с артефактом.

## Проверка перед релизом

```bash
.venv/bin/python -m pip show <пакет>   # License / Classifier
```
