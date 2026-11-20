"""Регрессии пагинации модели (P0-1).

fetchMore не должен сам инициировать следующую загрузку: иначе просмотр
папки на 100k+ фото за несколько секунд затягивает всю выборку в RAM.
"""

import time

from PySide6.QtWidgets import QApplication

from app.models import PhotoListModel


def _photos(n: int) -> list[dict]:
    return [
        {"path": f"/p/{i}.jpg", "folder": "/p", "name": f"{i}.jpg", "size": 1, "mtime": 1}
        for i in range(n)
    ]


def _pump(app: QApplication, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def test_fetch_more_does_not_auto_chain(tmp_path):
    app = QApplication.instance() or QApplication([])
    model = PhotoListModel(str(tmp_path), thumb_size=32)
    model._page_size = 2
    model.setPhotos(_photos(10))
    assert model.photoCount() == 2

    model.fetchMore()
    assert model.photoCount() == 4

    # раньше здесь через 100 мс стартовал следующий fetchMore
    _pump(app, 0.4)
    assert model.photoCount() == 4, "fetchMore не должен догружать страницы сам"


def test_prefetch_next_loads_exactly_one_page(tmp_path):
    app = QApplication.instance() or QApplication([])
    model = PhotoListModel(str(tmp_path), thumb_size=32)
    model._page_size = 3
    model.setPhotos(_photos(10))
    assert model.photoCount() == 3

    model.prefetch_next()
    assert model.photoCount() == 6

    _pump(app, 0.4)
    assert model.photoCount() == 6
