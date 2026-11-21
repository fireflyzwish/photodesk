"""Меню главного окна: «Вид» (сортировка), «Размер эскизов», «Тема», сохранение."""

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from app.config import settings
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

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
tmp = Path(tempfile.mkdtemp(prefix="pd_theme_"))
src = tmp / "photos"
src.mkdir()
Image.new("RGB", (40, 30), (10, 10, 200)).save(src / "a.jpg", "JPEG", quality=90)

# общие настройки приложения: до построения окна фиксируем тёмную тему,
# иначе проверка «по умолчанию тёмная» зависит от чужого сохранённого
# состояния (например, светлой темы, выбранной вручную или ранним прогоном)
_qs = settings()
_orig_theme = _qs.value("theme", "dark")
_orig_thumb = _qs.value("thumb_size", "medium")
_qs.setValue("theme", "dark")
# проверка «по умолчанию Средние» не должна зависеть от настроек пользователя
_qs.setValue("thumb_size", "medium")
_qs.sync()
w = MainWindow(tmp / "data")

# --- модуль темы ---------------------------------------------------------
pal_d = theme.set_theme("dark")
check(theme.current()["name"] == "dark", "current() == dark")
qss_dark = theme.build_qss(pal_d)
pal_l = theme.set_theme("light")
qss_light = theme.build_qss(pal_l)
check(qss_dark != qss_light, "QSS тёмной и светлой темы различается")
check(pal_d["window"] != pal_l["window"], "цвет фона у тем разный")
check(isinstance(theme.color("accent"), QColor), "color() возвращает QColor")
check("background: #f6f2e9" in qss_light, "светлый QSS содержит кремовый фон")
check(pal_l["window"] == "#f6f2e9", "светлая тема: кремовый фон")
check(pal_l["text"] == "#111111" and pal_l["text_bright"] == "#000000",
      "светлая тема: чёрные шрифты")
check(pal_d["tree_text"] == "#ffffff", "тёмная тема: шрифт дерева белый")
check(pal_l["tree_text"] == "#000000", "светлая тема: шрифт дерева чёрный")
check("color: #ffffff" in qss_dark, "тёмный QSS: белый шрифт в дереве")
check("color: #000000" in qss_light, "светлый QSS: чёрный шрифт в дереве")
_sel_rule_dark = qss_dark.split("#folderTree::item:selected")[1].split("}")[0]
check("color: #ffffff" in _sel_rule_dark,
      "тёмный QSS: выделенный элемент с белым шрифтом")
_sel_rule_light = qss_light.split("#folderTree::item:selected")[1].split("}")[0]
check("color: #000000" in _sel_rule_light,
      "светлый QSS: выделенный элемент с чёрным шрифтом")
check("QListView#photoGrid" in qss_dark and "QWidget#emptyPage" in qss_dark,
      "тёмный QSS: холст сетки и пустая страница стилизованы")
check("QListView#photoGrid" in qss_light and "QWidget#emptyPage" in qss_light,
      "светлый QSS: холст сетки и пустая страница стилизованы")
_grid_rule_dark = qss_dark.split("QListView#photoGrid")[1].split("}")[0]
check("background: #1e1e1e" in _grid_rule_dark,
      "тёмный QSS: холст сетки цвета окна")
check("background: #1e1e1e" in qss_dark, "тёмный QSS содержит тёмный фон")
check("QDialog" in theme.build_dialog_qss(pal_l), "build_dialog_qss работает")
theme.set_theme("dark")

# --- меню главного окна: Вид / Размер эскизов / Тема ----------------------
bar = w.menuBar()
menus = {}
for a in bar.actions():
    if a.menu():
        menus[a.text()] = a.menu()
check(set(menus) >= {"Файл", "Вид", "Размер эскизов", "Тема", "Сервис", "Справка"},
      "строка меню: «Вид», «Размер эскизов», «Тема» — отдельные пункты")
bar_order = [a.text() for a in bar.actions() if a.menu()]
check(bar_order.index("Вид") < bar_order.index("Сервис"),
      "«Вид» стоит перед «Сервис»")

titles = [m.title() for m in menus["Вид"].findChildren(__import__("PySide6.QtWidgets", fromlist=["QMenu"]).QMenu)]
check("Файлы" in titles and "Папки" in titles,
      "«Вид»: подменю «Файлы» и «Папки»")
check(all(a.isEnabled() for a in menus["Вид"].actions()),
      "«Вид»: отключённых заголовков-разделителей больше нет")
files_menu = next(m for m in menus["Вид"].findChildren(__import__("PySide6.QtWidgets", fromlist=["QMenu"]).QMenu) if m.title() == "Файлы")
check(files_menu.actions()[0].isChecked(), "«Вид»: по умолчанию «По имени»")
check([a.text() for a in files_menu.actions() if not a.isSeparator()]
      == ["По имени", "По дате", "По размеру", "По возрастанию", "По убыванию"],
      "«Вид → Файлы»: сортировка, разделитель, порядок")
check(sum(1 for a in files_menu.actions() if a.isSeparator()) == 1,
      "«Вид → Файлы»: между сортировкой и порядком есть разделитель")

folders_menu = next(m for m in menus["Вид"].findChildren(__import__("PySide6.QtWidgets", fromlist=["QMenu"]).QMenu) if m.title() == "Папки")
folder_items = [a.text() for a in folders_menu.actions() if not a.isSeparator()]
check(folder_items[:3] == ["По имени", "По дате", "По размеру"],
      "«Вид → Папки»: сортировка по имени/дате/размеру")
check(folder_items[-2:] == ["По возрастанию", "По убыванию"],
      "«Вид → Папки»: порядок по возрастанию/убыванию")
check(sum(1 for a in folders_menu.actions() if a.isSeparator()) == 1,
      "«Вид → Папки»: между сортировкой и порядком есть разделитель")
check(folders_menu.actions()[0].isChecked(), "«Вид → Папки»: по умолчанию «По имени»")
check(folders_menu.actions()[-2].isChecked(), "«Вид → Папки»: по умолчанию «По возрастанию»")

# левая панель больше не содержит собственного блока сортировки
from PySide6.QtWidgets import QLabel as _QLabel

check(not any(lbl.text().startswith("Сортировка папок") for lbl in w.findChildren(_QLabel)),
      "левая панель: блок «Сортировка папок» удалён")
check(not hasattr(w, "folder_sort_combo"), "левая панель: нет выпадающего списка сортировки")

# выбор в меню «Вид → Папки» применяется и сохраняется
folders_menu.actions()[2].trigger()
check(w._folder_sort == "size", "«Вид → Папки»: «По размеру» применилось")
check(w.settings.value("folder_sort") == "size", "«Вид → Папки»: выбор сохранён")
check(folders_menu.actions()[2].isChecked(), "«Вид → Папки»: галочка переехала")
folders_menu.actions()[-1].trigger()
check(w._folder_sort_desc and w.settings.value("folder_sort_dir") == "desc",
      "«Вид → Папки»: «По убыванию» применилось и сохранилось")
check(folders_menu.actions()[-1].isChecked() and not folders_menu.actions()[-2].isChecked(),
      "«Вид → Папки»: галочка порядка переехала")
folders_menu.actions()[0].trigger()
folders_menu.actions()[-2].trigger()
check(w._folder_sort == "name" and not w._folder_sort_desc,
      "«Вид → Папки»: настройки вернулись к имени и возрастанию")

titles = [a.text() for a in menus["Размер эскизов"].actions()]
check(titles == ["Маленькие", "Средние", "Большие", "Огромные"],
      "«Размер эскизов»: маленькие, средние, большие, огромные")
check(menus["Размер эскизов"].actions()[1].isChecked(),
      "«Размер эскизов»: по умолчанию «Средние»")

titles = [a.text() for a in menus["Тема"].actions()]
check(titles == ["Светлая", "Тёмная"], "«Тема»: светлая, тёмная")
check(menus["Тема"].actions()[1].isChecked(), "«Тема»: по умолчанию «Тёмная»")

# --- действия темы -------------------------------------------------------
check(set(w._theme_actions) == {"light", "dark"}, "действия темы light/dark")
check(w._theme_actions["light"].text() == "Светлая", "подпись «Светлая»")
check(w._theme_actions["dark"].text() == "Тёмная", "подпись «Тёмная»")
check(w._theme_actions["dark"].isChecked(), "по умолчанию отмечена тёмная")

# --- переключение через QAction ------------------------------------------
w._theme_actions["light"].trigger()
check(theme.current()["name"] == "light", "trigger «Светлая» переключил палитру")
check(w.settings.value("theme") == "light", "тема сохранена в настройках")
check(w._theme_actions["light"].isChecked(), "галочка переехала на «Светлая»")
check(not w._theme_actions["dark"].isChecked(), "с «Тёмная» галочка снята")
check("background: #f6f2e9" in w.styleSheet(), "QSS окна стал кремовым")
viewer = w.photo_page.view.backgroundBrush().color().name()
check(viewer == theme.color("viewer_bg").name(), "фон просмотрщика обновлён")

w._theme_actions["dark"].trigger()
check(theme.current()["name"] == "dark", "trigger «Тёмная» вернул тёмную тему")
check(w.settings.value("theme") == "dark", "сохранено dark")
check(w._theme_actions["dark"].isChecked(), "галочка снова на «Тёмная»")
check("background: #1e1e1e" in w.styleSheet(), "QSS окна снова тёмный")

# --- восстановление темы при новом окне ----------------------------------
w._set_theme("light")
# сортировка папок тоже должна пережить перезапуск
w._folder_sort_actions["size"].trigger()
w._folder_desc_act.trigger()
w2 = MainWindow(tmp / "data2")
check(theme.current()["name"] == "light", "новое окно восстановило светлую тему")
check(w2._theme_actions["light"].isChecked(), "в новом окне отмечена «Светлая»")
check(w2._folder_sort == "size", "новое окно восстановило сортировку папок")
check(w2._folder_sort_actions["size"].isChecked() and w2._folder_desc_act.isChecked(),
      "в новом окне отмечены «По размеру» и «По убыванию»")
w2.close()
# вернуть сортировку папок как было
w._folder_sort_actions["name"].trigger()
w._folder_asc_act.trigger()

# --- возврат настроек как было -------------------------------------------
# тему пишут несколько экземпляров QSettings (этот тест, w, w2) —
# синхронизируем все, иначе неочищенный кеш одного из них
# затирает восстановленное значение при выходе из процесса
for _s in {_qs, w.settings, w2.settings}:
    _s.setValue("theme", _orig_theme)
    _s.setValue("thumb_size", _orig_thumb)
    _s.sync()
theme.set_theme("dark")
w.close()
print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
