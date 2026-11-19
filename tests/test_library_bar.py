"""Полоса статистики, обзор «Все папки», слайдер эскизов, заглушки (Реф. 3/1)."""

import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import theme
from app.main_window import MainWindow
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])


def pump(seconds: float):
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
tmp = Path(tempfile.mkdtemp(prefix="pd_bar_"))


def make_rows(folder: Path, count: int, color):
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(count):
        p = folder / f"img_{i}.jpg"
        Image.new("RGB", (400, 300), color).save(p, "JPEG", quality=85)
        rows.append({"path": str(p), "folder": str(folder), "name": p.name,
                     "size": p.stat().st_size, "mtime": int(p.stat().st_mtime)})
    return rows


# --- пустая база на старте: обзор пуст, полоса скрыта ---------------------
w = MainWindow(tmp / "data")
_orig_theme = w.settings.value("theme", "dark")
check(w.stack.currentWidget() is w.empty, "старт с пустой базы: подсказка")
check(w.stats_bar.isHidden(), "пустая база: полоса статистики скрыта")

# --- данные ----------------------------------------------------------------
f1 = tmp / "Alpha"
f2 = tmp / "Beta" / "Sub"
rows = make_rows(f1, 3, (200, 30, 30)) + make_rows(f2, 2, (30, 60, 200))
w.catalog.upsert_photos(rows)
w.catalog.replace_root_scan(
    str(tmp),
    {str(tmp): 5, str(f1): 3, str(f2.parent): 2, str(f2): 2},
)

# --- обзор «Все папки» -----------------------------------------------------
w._load_overview()
pump(3.0)
check(w.stack.currentWidget() is w.grid, "обзор: показана сетка")
check(not w.stats_bar.isHidden(), "обзор: полоса статистики видна")
label = w.stats_label.text()
check(label.startswith("Показано 5 фото в 2 папках"), f"строка итога: {label!r}")
check(" с)" in label, "в строке есть время в секундах")
check("МБ (" in label, "в строке есть размер в МБ")
check("Пикс" in label, "в строке есть пиксели")
check(w.model.rowCount() == 8,
      f"5 фото + 2 заголовка + 1 разделитель (got {w.model.rowCount()})")
check(w._current_folder is None, "в обзоре папка не выбрана")
check(w.tree.currentItem() is None, "в обзоре в дереве нет выделения")

# --- переход в папку -------------------------------------------------------
w._on_folder_selected(str(f1))
pump(3.0)
check(not w.stats_bar.isHidden(), "в папке полоса видна")
label = w.stats_label.text()
check(label.startswith("Показано 3 фото в 1 папке"), f"итог папки: {label!r}")
check(w._current_folder == str(f1), "текущая папка выбрана")
check(w.model.rowCount() == 3, "в папке только её фото")

# --- кнопка «Назад ко всем папкам» ----------------------------------------
w._back_to_all_folders()
pump(3.0)
label = w.stats_label.text()
check(label.startswith("Показано 5 фото в 2 папках"), "после «Назад» снова обзор")
check(w._current_folder is None, "в обзоре выделение папки снято")
check(w.tree.currentItem() is None, "дерево без выделения после «Назад»")

# --- поиск обновляет полосу; очистка возвращает в обзор --------------------
w.search.setText("img_1")
w._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)
label = w.stats_label.text()
check(label.startswith("Показано 2 фото в 2 папках"), f"итог поиска: {label!r}")
w.search.setText("")
w._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)
label = w.stats_label.text()
check(label.startswith("Показано 5 фото в 2 папках"), "очистка поиска → обзор")

# --- поиск по ИМЕНИ ПАПКИ (а не только файла) -----------------------------
w.search.setText("Alpha")
w._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)
label = w.stats_label.text()
check(label.startswith("Показано 3 фото в 1 папке"),
      f"поиск по имени папки: {label!r}")
w.search.setText("Sub")
w._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)
label = w.stats_label.text()
check(label.startswith("Показано 2 фото в 1 папке"),
      f"поиск по вложенной папке: {label!r}")
w.search.setText("")
w._flush_search()  # поиск с паузой: выполнить сразу
pump(3.0)

# --- слайдер размера эскизов ↔ меню «Вид» ---------------------------------
check(w.size_slider.value() == 1, "слайдер стартует на среднем")
w.size_slider.setValue(0)
check(w._thumb_size_key == "small", "слайдер влево → маленькие эскизы")
check(w._size_actions["small"].isChecked(), "меню «Маленькие» отмечено")
check(w.size_slider.value() == 0, "значение слайдера 0")
w._size_actions["large"].trigger()
check(w.size_slider.value() == 2, "меню «Большие» → слайдер вправо")
check(w._thumb_size_key == "large", "меню задаёт размер")
w.size_slider.setValue(1)

# --- сортировка «Вид» запоминается -----------------------------------------
check(w._sort == "name", "по умолчанию сортировка по имени")
check(w._sort_actions["name"].isChecked(), "меню: «По имени» отмечен")
w._sort_actions["date"].trigger()
check(w._sort == "date", "меню «По дате» переключило сортировку")
check(w.settings.value("sort") == "date", "сортировка сохранена в настройках")
check(w._sort_actions["date"].isChecked() and not w._sort_actions["name"].isChecked(),
      "галочка переехала на «По дате»")
w_sort2 = MainWindow(tmp / "data_sort")
check(w_sort2._sort == "date", "новое окно восстановило сортировку")
check(w_sort2._sort_actions["date"].isChecked(), "в новом окне отмечен «По дате»")
w_sort2.close()
w._sort_actions["name"].trigger()

# --- полоса статистики в QSS обеих тем ------------------------------------
theme.set_theme("dark")
check("background: #0f2b3d" in theme.build_qss(), "тёмная тема: цвет полосы")
check("background: #dcecf9" in theme.build_qss(theme.LIGHT),
      "светлая тема: цвет полосы")

# --- редактор: автоулучшение, освещение и гистограмма убраны --------------
page = w.photo_page
check(not hasattr(page, "lucky_btn"), "«Не могу дождаться удачи» убрано")
check(not hasattr(page, "auto_contrast_btn"), "«Авто-контраст» убран")
check(not hasattr(page, "auto_color_btn"), "«Авто-цвет» убран")
check(not hasattr(page, "fill_light_slider"), "слайдер «Освещение» убран")
check(not hasattr(page, "hist_box"), "блок гистограммы убран")
all_texts = " ".join(lbl.text() for lbl in page.findChildren(QLabel))
check("Гистограмма" not in all_texts, "упоминаний гистограммы не осталось")
check("Освещение" not in all_texts, "упоминаний освещения не осталось")
check(page.exif_hint.text() == "EXIF-данные недоступны", "EXIF-строка осталась")

# --- возврат настроек ------------------------------------------------------
w.settings.setValue("theme", _orig_theme)
w.settings.sync()
theme.set_theme("dark")
w.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
