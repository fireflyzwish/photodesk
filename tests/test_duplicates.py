"""Поиск дубликатов: хеши, группировка, кеш базы, страница, меню."""

import hashlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import cv2

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app.main_window as mw
from app import hashing
from app.catalog import Catalog
from app.hashindex import HashSnapshot, compute_edges, format_dhash
from app.imaging import process_image
from app.main_window import MainWindow
from app.models import ROW_PHOTO, PhotoListModel
from app.views import duplicates as dup_mod
from app.views.duplicates import DuplicatesPage
from app.workers import thumb_dest_for
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import QApplication, QProgressBar

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


app = QApplication.instance() or QApplication([])

# настройки теста могут остаться от прошлого запуска — изолируемся во временный
# INI, чтобы не читать пользовательский photodesk.ini (и не портить его),
# а дефолт порога (~81 %) проверялся на чистом листе
try:
    from app.config import settings as _cfg0

    _s0 = _cfg0()
    _s0.remove("duplicates/scope")
    _s0.remove("duplicates/similarity_threshold")
    # этот скрипт проверяет семантический конвейер; рабочее пространство по
    # умолчанию теперь DINOv2, поэтому явно включаем semantic.
    _s0.setValue("duplicates/embedding_space", "semantic")
    _s0.sync()
except Exception:
    pass


def pump(seconds: float):
    app.processEvents()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def wait_search(page, timeout: float = 30.0) -> bool:
    """Дождаться конца фонового поиска на странице."""
    end = time.monotonic() + timeout
    while page.searching and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.02)
    app.processEvents()
    return not page.searching


def norm(p) -> str:
    return os.path.normpath(str(p))


def grid_photo_rows(model):
    """Индексы только фото-строк ленты (без заголовков папок и разделителей)."""
    return [
        model.index(r, 0)
        for r in range(model.rowCount())
        if model.data(model.index(r, 0), PhotoListModel.RowKindRole) == ROW_PHOTO
    ]


def grid_paths(model):
    return {model.data(i, PhotoListModel.PathRole) for i in grid_photo_rows(model)}


def select_path(page, path):
    """Отметить файл в ленте (эквивалент клика с Ctrl)."""
    for index in grid_photo_rows(page._grid_model):
        if page._grid_model.data(index, PhotoListModel.PathRole) == path:
            page._grid.selectionModel().select(
                index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
            return True
    return False


def is_selected(page, path):
    for index in grid_photo_rows(page._grid_model):
        if page._grid_model.data(index, PhotoListModel.PathRole) == path:
            return page._grid.selectionModel().isSelected(index)
    return False


ROLE = int(Qt.ItemDataRole.UserRole)

tmp = Path(tempfile.mkdtemp(prefix="pd_dup_"))

# --- hashing: sha256, hamming, группировка ---------------------------------
f1 = tmp / "one.bin"
f1.write_bytes(b"hello photo desk")
check(
    hashing.sha256_file(str(f1)) == hashlib.sha256(b"hello photo desk").hexdigest(),
    "sha256_file совпадает с hashlib",
)

a = "0" * 16                       # биты 0..63 = 0
b = f"{0b11:016x}"                 # 2 бита
c = f"{0b111111 << 10:016x}"       # биты 10..15 (6 бит)
check(hashing.hamming(a, b) == 2, "hamming: 2 бита")
check(hashing.hamming(a, c) == 6, "hamming: 6 бит")

g = hashing.group_exact([("p1", a), ("p2", a), ("p3", c)])
check(len(g) == 1 and set(g[0]) == {"p1", "p2"}, "group_exact: одинаковые вместе")
check(
    hashing.group_exact([("p1", a), ("p2", c)]) == [],
    "group_exact: разные хеши — групп нет",
)

gs = hashing.group_similar([("p1", [a]), ("p2", [b]), ("p3", [c])], 5)
check(
    [set(x) for x in gs] == [{"p1", "p2"}],
    f"group_similar: dist 2 группируется, dist 6+8 нет (got {gs})",
)
check(
    hashing.group_similar([("x", [a]), ("y", [f"{0b11111:016x}"])]) == [["x", "y"]],
    "group_similar: порог 5 бит — группа есть",
)
check(
    hashing.group_similar([("x", [a]), ("y", [f"{0b111111:016x}"])], 5) == [],
    "group_similar: 6 бит — группы нет",
)
gs3 = hashing.group_similar([("p1", [a]), ("p2", [a]), ("p3", [a])])
check(len(gs3) == 1 and len(gs3[0]) == 3, "group_similar: три одинаковых — одна группа")

# порог похожести регулируется (analog digiKam Similarity Range)
check(hashing.band_widths(5) == (11, 11, 11, 11, 10, 10), "band_widths(5) — прежние 6 полос")
check(hashing.band_widths(0) == (64,), "band_widths(0) — одна полоса на весь хеш")
check(len(hashing.band_widths(8)) == 9, "band_widths(8) — 9 полос по теореме Пиганьо")
check(
    hashing.band_widths(8) == (8,) * 9,
    "band_widths(8): девять 8-битных полос (с перекрытием: 72 > 64+8)",
)
check(hashing.similarity_pct(0) == 100.0, "similarity_pct(0) = 100 %")
check(abs(hashing.similarity_pct(5) - 92.1875) < 0.01, "similarity_pct(5) ≈ 92 %")
check(
    hashing.group_similar([("x", [a]), ("y", [c])], 6) == [["x", "y"]],
    "group_similar: порог 6 бит — dist 6 группируется",
)
check(
    hashing.group_similar([("x", [a]), ("y", [c])], 0) == [],
    "group_similar: порог 0 бит (100 %) — dist 6 не группируется",
)
check(
    hashing.group_similar([("x", [a]), ("y", [a])], 0) == [["x", "y"]],
    "group_similar: порог 0 бит — идентичные отпечатки вместе",
)

# dHash: один кадр в двух форматах (JPEG + без потерь PNG) — расстояние 0
grad = Image.new("RGB", (320, 240))
px = grad.load()
for y in range(240):
    for x in range(320):
        v = (x * 200) // 319
        px[x, y] = (v, (v + y * 3) % 256, 255 - v)
g_jpg = tmp / "g1.jpg"
g_png = tmp / "g2.png"
grad.save(g_jpg, "JPEG", quality=90)
with Image.open(g_jpg) as im:      # те же пиксели, что декодирует JPEG
    im.save(g_png, "PNG")
d1 = hashing.dhash_file(str(g_jpg))
d2 = hashing.dhash_file(str(g_png))
check(d1 is not None and d1 == d2, "dhash: JPEG и PNG одного кадра идентичны")
noise = Image.effect_noise((320, 240), 64)
noise_path = tmp / "noise.jpg"
noise.save(noise_path, "JPEG", quality=90)
d3 = hashing.dhash_file(str(noise_path))
check(
    d3 is not None and hashing.min_hamming(d1, d3) > 5,
    "dhash: заведомо другой кадр — расстояние > 5",
)
check(hashing.dhash_file(str(tmp / "no_such.jpg")) is None, "dhash: отсутствующий файл — None")

# --- catalog: кеш хешей и область поиска -----------------------------------
cat = Catalog(tmp / "dup.db")
dummy = tmp / "dummy.jpg"
dummy.write_bytes(b"x" * 10)
cat.hash_cache_put(str(dummy), 10, 100, sha256="aa")
cat.hash_cache_put(str(dummy), 10, 100, dhash="bb")
row = cat.hash_cache_get(str(dummy))
check(
    row and row["sha256"] == "aa" and row["dhash"] == "bb",
    "кеш: разные проходы дополняют поля",
)
cat.hash_cache_put(str(dummy), 20, 200, sha256="cc")
row = cat.hash_cache_get(str(dummy))
check(
    row and row["sha256"] == "cc" and row["dhash"] is None,
    "кеш: смена size/mtime сбрасывает старые поля",
)
cat.drop_hash_cache([str(dummy)])
check(cat.hash_cache_get(str(dummy)) is None, "кеш: drop_hash_cache удаляет строку")

# --- библиотека: точная пара, похожая пара, уникальный файл ----------------
lib = tmp / "photos"
(lib / "a").mkdir(parents=True)
(lib / "b").mkdir()
(lib / "c").mkdir()
(lib / "d").mkdir()

orig = lib / "a" / "orig.jpg"      # шум — для точного дубликата
copy = lib / "b" / "copy.jpg"      # байт-в-байт копия orig
shot1 = lib / "c" / "shot1.jpg"    # градиент в JPEG
shot2 = lib / "c" / "shot2.png"    # те же пиксели в PNG (похожий, не точный)
uniq = lib / "d" / "uniq.jpg"      # другой шум — единичный

Image.effect_noise((320, 240), 64).save(orig, "JPEG", quality=90)
shutil.copyfile(orig, copy)
grad.save(shot1, "JPEG", quality=90)
with Image.open(shot1) as im:
    im.save(shot2, "PNG")
Image.effect_noise((320, 240), 64).save(uniq, "JPEG", quality=90)

entries = []
for p in (orig, copy, shot1, shot2, uniq):
    st = p.stat()
    entries.append(
        {"path": norm(p), "folder": norm(p.parent), "name": p.name,
         "size": st.st_size, "mtime": int(st.st_mtime)}
    )
cat.add_root(str(lib))
cat.upsert_photos(entries)

check(len(cat.photos_for_search(None)) == 5, "photos_for_search: вся база — 5 файлов")
check(
    {p["path"] for p in cat.photos_for_search(norm(lib / "c"))}
    == {norm(shot1), norm(shot2)},
    "photos_for_search: scope — только поддерево папки",
)

# --- страница: поиск по библиотеке -----------------------------------------
thumbs = str(tmp / "thumbs")
page = DuplicatesPage(cat, thumbs)  # область по умолчанию — вся библиотека
check(not page.searching, "страница: поиск не стартует сам по себе")
page.ensure_search()
check(wait_search(page), "страница: поиск завершился")

check(
    len(page.exact_groups) == 1
    and set(page.exact_groups[0]) == {norm(orig), norm(copy)},
    f"точные: одна группа orig+copy (got {page.exact_groups})",
)
sim_sets = {frozenset(g) for g in page.similar_groups}
check(
    frozenset({norm(shot1), norm(shot2)}) in sim_sets,
    "похожие: JPEG+PNG одного кадра в одной группе",
)
check(
    frozenset({norm(orig), norm(copy)}) in sim_sets,
    "похожие: копии попадают и в похожие (расстояние 0)",
)
check(len(page.similar_groups) == 2, f"похожие: ровно 2 группы (got {page.similar_groups})")
check(norm(uniq) not in {p for g in page.similar_groups for p in g}, "уникальный файл — не в группах")

# группы: колонки «Папка / Файлов / Похожесть», имя папки вместо «Группа N»
check(page._groups_exact.topLevelItemCount() == 1, "список групп точных: 1 группа")
check(page._groups_similar.topLevelItemCount() == 2, "список групп похожих: 2 группы")
check(page._tabs.tabText(0) == "Точные (1)", f"заголовок вкладки точных (got {page._tabs.tabText(0)!r})")
check(page._tabs.tabText(1) == "Похожие (2)", f"заголовок вкладки похожих (got {page._tabs.tabText(1)!r})")
hdr = page._groups_exact.headerItem()
check(
    [hdr.text(0), hdr.text(1), hdr.text(2)] == ["Папка", "Файлов", "Похожесть"],
    f"колонки списка групп (got {[hdr.text(i) for i in range(3)]})",
)
grp = page._groups_exact.topLevelItem(0)
check(
    grp.text(0) == "a ↔ b · 2 папки",
    f"группа из разных папок отмечена меткой (got {grp.text(0)!r})",
)
check(grp.text(1) == "2", f"колонка «Файлов» (got {grp.text(1)!r})")
check(grp.text(2) == "100 %", f"точная группа — 100 % (got {grp.text(2)!r})")
sim_labels = {page._groups_similar.topLevelItem(i).text(0) for i in range(2)}
check(
    sim_labels == {"a ↔ b · 2 папки", "c"},
    f"в «Похожих» группы названы папками (got {sim_labels})",
)
check(
    all(page._groups_similar.topLevelItem(i).text(2) == "100 %" for i in range(2)),
    "похожие с расстоянием 0 — 100 %",
)

# выбрана первая группа, её лента показана справа (как на главной странице)
check(page._tabs.currentIndex() == 0, "активна вкладка «Точные»")
check(page._groups_exact.currentItem() is not None, "первая группа выбрана автоматически")
check(
    grid_paths(page._grid_model) == {norm(orig), norm(copy)},
    "лента группы содержит orig и copy",
)
check(
    "«a ↔ b»" in page._group_lbl.text() and "2 файла" in page._group_lbl.text(),
    f"заголовок ленты (got {page._group_lbl.text()!r})",
)

# ничего не отмечено по умолчанию
check(len(page._checked) == 0, "по умолчанию ничего не отмечено")
check(
    all(not page._grid.selectionModel().isSelected(i) for i in grid_photo_rows(page._grid_model)),
    "карточки ленты не отмечены",
)
check(
    not page._del_btn.isEnabled() and page._del_btn.text() == "В Корзину (0)",
    "кнопка «В Корзину» выключена без отметок",
)

# --- отметки и удаление (с подменённой Корзиной) ---------------------------
emitted = []
page.photosDeleted.connect(emitted.append)
orig_question = dup_mod.QMessageBox.question
orig_recycle = dup_mod.move_to_recycle_bin
fake_deleted = []


def fake_recycle(paths):
    for p in paths:
        if os.path.exists(p):
            os.remove(p)
            fake_deleted.append(p)
    return list(paths), []


dup_mod.QMessageBox.question = staticmethod(
    lambda *args, **kwargs: dup_mod.QMessageBox.StandardButton.Yes
)
dup_mod.move_to_recycle_bin = fake_recycle
try:
    check(select_path(page, norm(copy)), "копия найдена в ленте")
    pump(0.05)
    check(page._checked == {norm(copy)}, "отметка карточки попала в модель")
    check(
        page._del_btn.isEnabled() and page._del_btn.text() == "В Корзину (1)",
        f"кнопка: 1 отмечен (got {page._del_btn.text()!r})",
    )

    # отметки переживают переключение вкладок
    page._tabs.setCurrentIndex(1)
    pump(0.05)
    check(
        grid_paths(page._grid_model) in (
            {norm(shot1), norm(shot2)},
            {norm(orig), norm(copy)},
        ),
        "лента «Похожих» показывает выбранную группу",
    )
    page._tabs.setCurrentIndex(0)
    pump(0.05)
    check(page._checked == {norm(copy)}, "отметка сохранилась после переключения вкладок")
    check(is_selected(page, norm(copy)), "галочка восстановлена в ленте")

    # групповые кнопки
    page._mark_all_in_group()
    pump(0.05)
    # эталон в «Отметить всех» не входит (референс не удаляют первым)
    ref_exact = page._reference_of([norm(orig), norm(copy)])
    check(
        page._checked == {norm(orig), norm(copy)} - {ref_exact},
        f"«Отметить всех в группе» — всё, кроме эталона {ref_exact!r} "
        f"(got {page._checked})",
    )
    page._unmark_all()
    pump(0.05)
    check(not page._checked, "«Снять все отметки»")
    check(
        all(not page._grid.selectionModel().isSelected(i) for i in grid_photo_rows(page._grid_model)),
        "лента очищена от отметок",
    )

    # отметить только копию и удалить
    check(select_path(page, norm(copy)), "копия снова отмечена")
    pump(0.05)
    page._delete_checked()
    pump(0.1)
finally:
    dup_mod.QMessageBox.question = orig_question
    dup_mod.move_to_recycle_bin = orig_recycle

check(not copy.exists(), "копия удалена с диска")
check(norm(copy) in [norm(p) for p in page.deleted_paths], "deleted_paths содержит копию")
check(emitted and emitted[-1] == [norm(copy)], f"сигнал photosDeleted (got {emitted})")
row = cat._conn()
n = row.execute("SELECT COUNT(*) AS n FROM photos WHERE path=?", (norm(copy),)).fetchone()["n"]
row.close()
check(n == 0, "строка фото копии удалена из базы")
check(cat.hash_cache_get(norm(copy)) is None, "кеш хешей копии вычищен")
check(page._groups_exact.topLevelItemCount() == 0, "группа точных исчезла после удаления")
check(
    frozenset({norm(orig), norm(copy)}) not in {frozenset(g) for g in page.similar_groups},
    "группа похожих пересобрана без удалённой копии",
)
check(
    page._members_empty.isHidden() is False,
    "пустое состояние показано после удаления группы",
)
page._stop_search()

# --- страница: процент похожести и имя папки на заданных хешах -------------
page_fake = DuplicatesPage(cat, thumbs)
fake_info = {
    "p1": {"folder": norm(lib / "c"), "size": 10, "mtime": 1},
    "p2": {"folder": norm(lib / "c"), "size": 10, "mtime": 1},
    "p3": {"folder": norm(lib / "c"), "size": 10, "mtime": 1},
}
page_fake._info = fake_info
# снимок хешей (в новом движке группы собираются из _snap + _edges):
# p1 == p2, dist(p1, p3) = 6 бит; формат кэша — четыре поворота через запятую
page_fake._snap = HashSnapshot.from_rows(
    [
        ("p1", 10, 1, format_dhash([a] * 4)),
        ("p2", 10, 1, format_dhash([a] * 4)),
        ("p3", 10, 1, format_dhash([c] * 4)),
    ]
)
_ii, _jj, _dd = compute_edges(page_fake._snap.H, 8)
page_fake._edges = (8, _ii, _jj, _dd)
# реальные оценки (как после верификации): p2 идентичен, p3 отличается на 6 бит
page_fake._cache_scores = {}
if page_fake._new_ctrl is not None:
    pct06 = 1 - 6 / 64
    page_fake._new_ctrl.pair_pct = {
        ("p1", "p2"): 1.0, ("p2", "p1"): 1.0,
        ("p1", "p3"): pct06, ("p3", "p1"): pct06,
        ("p2", "p3"): pct06, ("p3", "p2"): pct06,
    }
pct = page_fake._group_similarity_pct(["p1", "p3"])
check(
    abs(pct - (1 - 6 / 64) * 100) < 0.01,
    f"процент похожести: 6 бит из 64 → 90.6 % (got {pct})",
)
page_fake._fill_groups(page_fake._groups_similar, [["p1", "p3"]], similar=True)
item = page_fake._groups_similar.topLevelItem(0)
check(item.text(0) == "c", f"группа одной папки называется папкой (got {item.text(0)!r})")
check(item.text(2) == "91 %", f"процент в колонке (got {item.text(2)!r})")
page_fake._stop_search()

# --- страница: порог похожести (analog digiKam Similarity Range) -----------
check(
    page._thr_slider.value() == hashing.DEFAULT_SIMILAR_THRESHOLD,
    f"слайдер порога по умолчанию — {hashing.DEFAULT_SIMILAR_THRESHOLD} бит",
)
check(
    page._thr_val.text()
    == f"{hashing.similarity_pct(hashing.DEFAULT_SIMILAR_THRESHOLD):.0f} %",
    f"метка порога по умолчанию (got {page._thr_val.text()!r})",
)
check(
    page._ref_combo.currentData() == "folder",
    "правило эталона по умолчанию — «Из текущей папки»",
)
check(
    page._thr_slider.isEnabled() and page._ref_combo.isEnabled(),
    "порог и эталон доступны после поиска",
)

# смена порога — мгновенная перегруппировка из кеша, без перепоиска
before_hashes = page_fake._snap.H.tolist()
page_fake._thr_slider.setValue(6)
pump(0.35)  # перегруппировка после debounce-таймера (250 мс)
check(
    page_fake._thr_val.text() == "91 %",
    f"метка порога 6 бит ≈ 91 % (got {page_fake._thr_val.text()!r})",
)
check(
    page_fake._thread is None and not page_fake.searching,
    "смена порога не запускает перепоиск",
)
check(
    page_fake._snap.H.tolist() == before_hashes,
    "смена порога не перехеширует файлы (кеш отпечатков цел)",
)
check(
    [set(g) for g in page_fake.similar_groups] == [{"p1", "p2", "p3"}],
    f"порог 6 бит: dist 6 включён в группу (got {page_fake.similar_groups})",
)
page_fake._thr_slider.setValue(0)
pump(0.35)  # debounce 250 мс
check(
    [set(g) for g in page_fake.similar_groups] == [{"p1", "p2"}],
    f"порог 0 бит (100 %): только идентичные отпечатки (got {page_fake.similar_groups})",
)
check(
    page_fake._thr_val.text() == "100 %",
    f"метка порога 0 бит (got {page_fake._thr_val.text()!r})",
)

# --- страница: правило выбора эталона (digiKam Reference Image) ------------
fake_info["p3"]["folder"] = norm(lib / "d")
fake_info["p1"]["mtime"] = 1
fake_info["p2"]["mtime"] = 5
fake_info["p3"]["mtime"] = 9
page_fake.current_folder = norm(lib / "c")
page_fake._thr_slider.setValue(6)  # все три файла — в одной группе
pump(0.35)  # debounce 250 мс
# для «Похожих» эталон — центр группы (первый путь), правило выбирает
# его среди равноправных кандидатов при сборке групп
check(
    page_fake._reference_of(["p1", "p2", "p3"]) == "p2",
    "эталон «Из текущей папки»: новейший файл текущей папки (p2)",
)
check(
    page_fake.similar_groups and page_fake.similar_groups[0][0] == "p2",
    f"центр группы — p2 по правилу «Из текущей папки» "
    f"(got {page_fake.similar_groups})",
)
check(
    page_fake._groups_similar.topLevelItem(0).text(2) == "95 %",
    "похожесть группы — от эталона p2: (0+6)/2 → 95 %"
    f" (got {page_fake._groups_similar.topLevelItem(0).text(2)!r})",
)
page_fake._ref_combo.setCurrentIndex(1)
pump(0.05)
check(
    page_fake._reference_of(["p1", "p2", "p3"]) == "p3",
    "эталон «По более новой дате»: самый новый файл группы (p3)",
)
check(
    page_fake._thread is None and not page_fake.searching,
    "смена правила эталона не запускает перепоиск",
)
check(
    page_fake.similar_groups and page_fake.similar_groups[0][0] == "p3",
    f"центр группы — p3 по правилу «По более новой дате» "
    f"(got {page_fake.similar_groups})",
)
check(
    page_fake._groups_similar.topLevelItem(0).text(2) == "91 %",
    "похожесть группы — от эталона p3: (6+6)/2 → 91 %"
    f" (got {page_fake._groups_similar.topLevelItem(0).text(2)!r})",
)
page_fake._ref_combo.setCurrentIndex(0)
pump(0.05)

# лента: эталон первым с пометкой, участники — с процентом к эталону
page_fake._tabs.setCurrentIndex(1)
page_fake._rebuild_feed()
pump(0.05)
check(
    "эталон: p2" in page_fake._group_lbl.text(),
    f"заголовок ленты называет эталон (got {page_fake._group_lbl.text()!r})",
)
rows = grid_photo_rows(page_fake._grid_model)
specs = {
    page_fake._grid_model.data(r, PhotoListModel.PathRole): (
        page_fake._grid_model.data(r, PhotoListModel.SpecRole) or ""
    )
    for r in rows
}
first_path = page_fake._grid_model.data(rows[0], PhotoListModel.PathRole)
check(first_path == "p2", f"эталон — первая карточка ленты (got {first_path})")
check(
    "эталон" in specs.get("p2", ""),
    f"карточка эталона помечена «эталон» (got {specs})",
)
check(
    "100 %" in specs.get("p1", ""),
    f"p1: 100 % к эталону p2 (got {specs.get('p1')!r})",
)
check(
    "91 %" in specs.get("p3", ""),
    f"p3: 91 % к эталону p2 (got {specs.get('p3')!r})",
)
page_fake._stop_search()

# --- страница: область = текущая папка -------------------------------------
page2 = DuplicatesPage(cat, thumbs, current_folder=norm(lib / "c"))
check(page2._rb_library.isChecked(), "radio «Библиотека» выбрана по умолчанию")
check(page2._rb_current.isEnabled(), "radio «Папка» активна при открытой папке")
page2._rb_current.setChecked(True)
page2.ensure_search()
check(wait_search(page2), "страница 2: поиск завершился")
check(page2.exact_groups == [], "scope=папка: точных дубликатов нет")
check(
    frozenset({norm(shot1), norm(shot2)}) in {frozenset(g) for g in page2.similar_groups},
    "scope=папка: похожая пара найдена",
)
all2 = {p for g in page2.similar_groups for p in g}
check(
    norm(uniq) not in all2 and norm(orig) not in all2,
    "scope=папка: файлы вне папки не включены",
)
check(len(page2._info) == 2, f"scope=папка: в поиске 2 файла (got {len(page2._info)})")

# смена текущей папки на «нет» → область переводится на библиотеку и перезапуск
page2.set_current_folder(None)
check(not page2._rb_current.isEnabled(), "radio «Папка» выключена без текущей папки")
check(page2._rb_library.isChecked(), "область автоматически переведена на библиотеку")
check(wait_search(page2), "страница 2: перезапуск поиска завершился")
check(
    len(page2._info) == 2,
    f"после перезапуска по всей библиотеке _info содержит только файлы "
    f"групп — сведения подгружаются для них (got {len(page2._info)})",
)
page2._stop_search()

# --- страница: переиспользование кэша миниатюры другого размера ------------
any_path = next(iter(page2._info))
big_thumb = os.path.join(thumbs, "reuse_big.jpg")
process_image(any_path, big_thumb, 64)
page2._info[any_path]["thumb"] = big_thumb
page2._grid_model.thumb_cache.clear()
page2._on_thumb_requested(any_path, big_thumb, 32)  # запрос меньшего размера
pm_reuse = page2._grid_model.thumbPixmap(any_path)
check(
    pm_reuse is not None and not pm_reuse.isNull(),
    "страница дубликатов: крупный кэш переиспользован",
)
dest32 = thumb_dest_for(thumbs, any_path, page2._info[any_path].get("mtime", 0), 32)
check(not os.path.exists(dest32), "страница дубликатов: регенерация не запускалась")

# --- перехеширование: принудительный пересчёт игнорирует кеш ---------------
sh1, sh2 = norm(shot1), norm(shot2)
row_before = cat.hash_cache_get(sh1)
check(
    row_before is not None and row_before["dhash"],
    "кеш отпечатков заполнен поиском",
)
# испортить кеш правдоподобно: size/mtime совпадают — обычный поиск
# поверил бы кешу и потерял бы группу похожих
cat.hash_cache_put(
    sh1, row_before["size"], row_before["mtime"],
    sha256=row_before["sha256"], dhash="0000000000000000",
)
page_rb = DuplicatesPage(cat, thumbs)
page_rb.ensure_search()
check(wait_search(page_rb), "поиск с испорченным кешем завершился")
poisoned = {frozenset(g) for g in page_rb.similar_groups}
# dHash для sh1 испорчен (нули), но пара сходится по признакам (ORB) —
# группа сохраняется даже с неверным отпечатком
check(
    frozenset({sh1, sh2}) in poisoned,
    "испорченный кеш не скрывает пару: кадры сходятся по признакам",
)
page_rb.start_rebuild()
check(wait_search(page_rb), "перехеширование завершилось")
rebuilt = {frozenset(g) for g in page_rb.similar_groups}
check(
    frozenset({sh1, sh2}) in rebuilt,
    "перехеширование восстановило группу по оригиналу",
)
row_after = cat.hash_cache_get(sh1)
check(
    row_after["dhash"] == row_before["dhash"],
    "кеш отпечатков перезаписан свежим dHash",
)
page_rb._stop_search()

# --- интеграция: меню, страница, последствия в главном окне ----------------
win = MainWindow(tmp / "data2")
check(win._dup_act.isEnabled(), "пункт меню «Поиск дубликатов» активен")
check(win._dup_page is None, "страница создаётся лениво при первом открытии")

lib2 = tmp / "lib2"
(lib2 / "dup").mkdir(parents=True)
d1 = lib2 / "dup" / "one.jpg"
d2 = lib2 / "dup" / "two.jpg"
Image.effect_noise((160, 120), 64).save(d1, "JPEG", quality=90)
shutil.copyfile(d1, d2)
win.catalog.add_root(str(lib2))
win.catalog.replace_root_scan(str(lib2), {str(lib2): 1, str(lib2 / "dup"): 1})
lib2_entries = []
for p in (d1, d2):
    st = p.stat()
    lib2_entries.append(
        {"path": norm(p), "folder": norm(p.parent), "name": p.name,
         "size": st.st_size, "mtime": int(st.st_mtime)}
    )
win.catalog.upsert_photos(lib2_entries)
win._on_folder_selected(norm(d1.parent))
pump(3.0)
check(win._current_folder == norm(d1.parent), "папка выбрана как текущая")

main_page = win.pages.widget(0)
dup_mod.QMessageBox.question = staticmethod(
    lambda *args, **kwargs: dup_mod.QMessageBox.StandardButton.Yes
)
dup_mod.move_to_recycle_bin = fake_recycle

# статус-бар: перехватываем showMessage — фоновый скан может перетереть
# сообщение об удалении, поэтому собираем все подписи подряд
status_msgs = []
orig_show = win.statusBar().showMessage


def spy_show(msg, *a, **k):
    status_msgs.append(str(msg))
    return orig_show(msg, *a, **k)


win.statusBar().showMessage = spy_show
try:
    # выше тест переключал область на «текущую папку», и выбор сохраняется
    # в настройках — сбрасываем, чтобы проверить значение по умолчанию
    from app.config import settings as _cfg

    _s = _cfg()
    _s.remove("duplicates/scope")
    _s.sync()
    win._dup_act.trigger()
    pump(0.1)
    page3 = win._dup_page
    check(win.pages.currentWidget() is page3, "меню переключило на страницу дубликатов")
    check(page3 is not None, "страница создана")
    check(
        page3 is not None and page3._rb_library.isChecked()
        and page3.current_folder == norm(d1.parent),
        "область поиска по умолчанию — вся библиотека, папка доступна",
    )
    page3._rb_current.setChecked(True)
    page3.ensure_search()
    check(wait_search(page3), "страница: поиск завершился")
    check(
        page3.exact_groups and set(page3.exact_groups[0]) == {norm(d1), norm(d2)},
        f"точная пара найдена (got {page3.exact_groups})",
    )
    check(grid_paths(page3._grid_model) == {norm(d1), norm(d2)}, "лента пары показана")

    # --- прогресс поиска показывает общая «Очередь задач», без дубля на странице ---
    check(
        page3.findChild(QProgressBar) is None,
        "страница: нет локальной полосы прогресса (он в очереди задач)",
    )
    # прогресс фазы уходит в общую очередь, а не в локальную полосу страницы
    win._on_dup_phase("Индекс хешей")
    win._on_dup_progress(30, 62, "x")
    check(
        "duplicates" in win._task_queue._tasks,
        "страница: задача поиска показана в очереди задач",
    )
    _dup_row = win._task_queue._tasks.get("duplicates")
    check(
        _dup_row is not None
        and _dup_row.title.text() == "Поиск дубликатов"
        and "30 из 62" in _dup_row.subtitle.text(),
        "страница: в карточке заголовок и подробности разделены",
    )
    win._task_queue.remove_task("duplicates")

    page3.start_rebuild()  # повторный проход — ловим состояния индикатора
    check(
        not page3._members_empty.isHidden()
        and "Выполняется поиск" in page3._members_empty.text(),
        "страница: сообщение о поиске видно, шкалы нет",
    )
    pump(0.1)
    check(wait_search(page3), "повторный поиск завершился")
    check(
        page3._members_empty.isHidden()
        or "Выполняется поиск" not in page3._members_empty.text(),
        "страница: сообщение о поиске убрано после завершения",
    )
    check(
        "duplicates" not in win._task_queue._tasks,
        "страница: задача убрана из очереди после поиска",
    )

    page3._mark_all_in_group()
    pump(0.05)
    check(page3._del_btn.isEnabled(), "кнопка удаления активна после отметки")
    # «Отметить всех» не отмечает эталон — для сценария «удалить всю группу»
    # доподмечаем остальных вручную (без кликов: Select в модели очистил бы
    # уже отмеченных)
    missing = set(page3._current_group_paths()) - page3._checked
    page3._checked.update(missing)
    page3._sync_grid_selection()
    page3._update_delete_btn()
    check(
        page3._checked == set(page3._current_group_paths()),
        f"отмечена вся группа перед удалением (got {page3._checked})",
    )
    page3._delete_checked()
    pump(0.1)
finally:
    dup_mod.QMessageBox.question = orig_question
    dup_mod.move_to_recycle_bin = orig_recycle

check(not d1.exists() and not d2.exists(), "оба файла удалены с диска")
check(not (lib2 / "dup").exists(), "glue: опустевшая папка удалена цепочкой")
check(win._current_folder is None, "glue: текущая папка удалена — возврат к обзору")
check(
    any("В Корзину: 2" in m and "удалено пустых папок: 1" in m for m in status_msgs),
    f"glue: статус об удалении (got {status_msgs})",
)
folders_now = [f["path"] for f in win.catalog.get_folders()]
check(norm(d1.parent) not in folders_now, "glue: папка вычищена из базы")

# назад — на страницу, откуда пришли
win.close()


# --- регрессионный тест: уникальность семантических эмбеддингов -------------
def test_semantic_embeddings_uniqueness():
    """Заведомо разные изображения не должны получать ложное 100% сходство."""
    import numpy as np
    from app.semantic import SEMANTIC_THRESHOLD, compute_embedding, cosine_similarity

    tmp = tempfile.mkdtemp()

    # Изображение 1: красный круг на чёрном фоне
    img1 = np.zeros((128, 128, 3), dtype=np.uint8)
    cv2.circle(img1, (64, 64), 30, (0, 0, 255), -1)
    p1 = os.path.join(tmp, "circle.jpg")
    cv2.imwrite(p1, img1)

    # Изображение 2: зелёный квадрат на чёрном фоне
    img2 = np.zeros((128, 128, 3), dtype=np.uint8)
    cv2.rectangle(img2, (20, 20), (100, 100), (0, 255, 0), -1)
    p2 = os.path.join(tmp, "square.jpg")
    cv2.imwrite(p2, img2)

    # Изображение 3: синий градиент на чёрном фоне
    img3 = np.zeros((128, 128, 3), dtype=np.uint8)
    for y in range(128):
        for x in range(128):
            img3[y, x] = [int(255 * x / 127), 0, 0]
    p3 = os.path.join(tmp, "blue_grad.jpg")
    cv2.imwrite(p3, img3)

    emb1 = compute_embedding(p1)
    emb2 = compute_embedding(p2)
    emb3 = compute_embedding(p3)

    check(emb1 is not None, "эмбеддинг круга не None")
    check(emb2 is not None, "эмбеддинг квадрата не None")
    check(emb3 is not None, "эмбеддинг градиента не None")

    if emb1 is not None and emb2 is not None:
        check(
            not np.allclose(emb1, emb2, atol=1e-5),
            "эмбеддинги круга и квадрата различаются",
        )
        sim12 = cosine_similarity(emb1, emb2)
        check(
            sim12 < SEMANTIC_THRESHOLD,
            f"сходство круг-квадрат ({sim12:.3f}) ниже порога ({SEMANTIC_THRESHOLD})",
        )

    if emb1 is not None and emb3 is not None:
        check(
            not np.allclose(emb1, emb3, atol=1e-5),
            "эмбеддинги круга и градиента различаются",
        )
        sim13 = cosine_similarity(emb1, emb3)
        check(
            sim13 < SEMANTIC_THRESHOLD,
            f"сходство круг-градиент ({sim13:.3f}) ниже порога ({SEMANTIC_THRESHOLD})",
        )

    if emb2 is not None and emb3 is not None:
        check(
            not np.allclose(emb2, emb3, atol=1e-5),
            "эмбеддинги квадрата и градиента различаются",
        )
        sim23 = cosine_similarity(emb2, emb3)
        check(
            sim23 < SEMANTIC_THRESHOLD,
            f"сходство квадрат-градиент ({sim23:.3f}) ниже порога ({SEMANTIC_THRESHOLD})",
        )


test_semantic_embeddings_uniqueness()


# --- регрессионный тест: возобновляемость семантической индексации -----------
def test_semantic_resume_after_crash():
    """После сбоя/отмены поиск достраивает индекс и не теряет файлы.

    Сценарий 1 (симуляция сбоя между пачками): в photo_semantic есть только
    часть файлов — поиск должен вычислить остальное и найти пару.
    Сценарий 2 (HashService успел раньше): dHash уже в file_hashes, но строк
    photo_semantic нет — такие файлы НЕ должны пропускаться (раньше баг
    пропуска по dhash-кэшу навсегда лишал их эмбеддинга).
    """
    import numpy as np
    from app.perceptual import compute_phash
    from app.semantic import compute_embedding, embedding_to_blob
    from app.views.duplicates import DuplicatesPage

    tmp = tempfile.mkdtemp()
    lib = Path(tmp) / "reslib"
    lib.mkdir()
    imgs = []
    for i, color in enumerate([(255, 0, 0), (0, 255, 0), (0, 0, 255),
                               (255, 255, 0), (255, 0, 255), (0, 255, 255)]):
        img = np.full((96, 96, 3), color[::-1], dtype=np.uint8)
        cv2.circle(img, (48, 48), 20, (255, 255, 255), -1)
        p = lib / f"img{i}.jpg"
        cv2.imwrite(str(p), img)
        imgs.append(p)

    cat = Catalog(Path(tmp) / "rescat.db")
    entries = []
    for p in imgs:
        st = p.stat()
        entries.append({
            "path": norm(p), "folder": norm(lib), "name": p.name,
            "size": st.st_size, "mtime": int(st.st_mtime),
        })
    cat.add_root(str(lib))
    cat.upsert_photos(entries)

    # --- Сценарий 1: «сбой» — сохранена только половина индекса --------------
    half = imgs[:3]
    rows = []
    for p in half:
        emb = compute_embedding(str(p))
        rows.append((
            norm(p), compute_phash(str(p)),
            embedding_to_blob(emb) if emb is not None else None,
            None, int(p.stat().st_mtime),
        ))
    cat.upsert_semantic(rows)
    n_before = len(cat.get_all_semantic())
    check(n_before == 3, f"симуляция сбоя: в photo_semantic 3 строки (got {n_before})")

    thumbs = os.path.join(tmp, "res_thumbs")
    page = DuplicatesPage(cat, thumbs)
    page.ensure_search()
    check(wait_search(page), "resume: поиск после сбоя завершился")

    n_after = len(cat.get_all_semantic())
    check(
        n_after == 6,
        f"resume: индекс достроен до 6 файлов (было 3, стало {n_after})",
    )
    page._stop_search()

    # --- Сценарий 2: dHash уже в file_hashes, photo_semantic пуста -----------
    cat2 = Catalog(Path(tmp) / "rescat2.db")
    cat2.add_root(str(lib))
    cat2.upsert_photos(entries)
    # HashService «успел» раньше: dHash в file_hashes, семантики нет
    for p in imgs:
        hashes = hashing.dhash_file(str(p))
        cat2.hash_cache_put(
            norm(p), p.stat().st_size, int(p.stat().st_mtime),
            sha256=None, dhash=format_dhash(hashes) if hashes else "",
        )
    check(len(cat2.get_all_semantic()) == 0, "сценарий 2: photo_semantic пуста")

    page2 = DuplicatesPage(cat2, os.path.join(tmp, "res_thumbs2"))
    page2.ensure_search()
    check(wait_search(page2), "сценарий 2: поиск завершился")
    n_final = len(cat2.get_all_semantic())
    check(
        n_final == 6,
        f"сценарий 2: файлы с dhash-кэшем получили эмбеддинги "
        f"(photo_semantic: {n_final}/6)",
    )
    page2._stop_search()


test_semantic_resume_after_crash()


# --- регрессионный тест: эмбеддинг полноразмерного «настоящего» фото ---------
def test_embedding_real_photo_size():
    """Баг mask_ratio: маска считалась на копии 128×128, а делилась на пиксели
    оригинала — любое фото мегапиксельного размера отбраковывалось как
    «пустое» (embedding=None) и поиск похожих не находил ничего."""
    import numpy as np
    from app.semantic import EMBEDDING_DIM, compute_embedding

    tmp = tempfile.mkdtemp()
    # «фото» 1600×1200: градиент + шум — как реальная фотография
    img = np.zeros((1200, 1600, 3), dtype=np.uint8)
    xx, yy = np.meshgrid(np.arange(1600), np.arange(1200))
    img[..., 0] = (xx * 255 // 1600).astype(np.uint8)
    img[..., 1] = (yy * 255 // 1200).astype(np.uint8)
    noise = np.random.default_rng(7).integers(0, 40, img.shape[:2], dtype=np.uint8)
    for c in range(3):
        img[..., c] = img[..., c].astype(np.int16) + noise
    img = img.astype(np.uint8)
    p = os.path.join(tmp, "big_photo.jpg")
    cv2.imwrite(p, img)

    emb = compute_embedding(p)
    check(emb is not None, "эмбеддинг полноразмерного фото (1600×1200) не None")
    if emb is not None:
        check(
            emb.shape[0] == EMBEDDING_DIM,
            f"размер эмбеддинга = EMBEDDING_DIM (got {emb.shape[0]} != {EMBEDDING_DIM})",
        )


test_embedding_real_photo_size()


# --- регрессионный тест: пересчёт записей со старой версией эмбеддинга -------
def test_stale_embedding_recomputed():
    """Строки photo_semantic с emb_ver < EMBEDDING_VERSION (в т.ч. с
    embedding=NULL после старого бага) пересчитываются при следующем поиске,
    а не пропускаются как «уже обработанные»."""
    import sqlite3

    import numpy as np
    from app.semantic import EMBEDDING_VERSION

    tmp = tempfile.mkdtemp()
    lib = Path(tmp) / "verlib"
    lib.mkdir()
    img = np.full((200, 200, 3), 30, dtype=np.uint8)
    cv2.circle(img, (100, 100), 60, (200, 220, 255), -1)
    p = lib / "one.jpg"
    cv2.imwrite(str(p), img)

    cat = Catalog(Path(tmp) / "vercat.db")
    st = p.stat()
    cat.upsert_photos([{
        "path": norm(p), "folder": norm(lib), "name": p.name,
        "size": st.st_size, "mtime": int(st.st_mtime),
    }])
    # «старый» индекс: строка есть, эмбеддинг NULL, версия 0
    cat.upsert_semantic([(norm(p), "abcd", None, None, int(st.st_mtime))])
    conn = sqlite3.connect(str(Path(tmp) / "vercat_similarity.db"))
    conn.execute("UPDATE photo_semantic SET emb_ver=0")
    conn.commit()
    conn.close()

    page = DuplicatesPage(cat, os.path.join(tmp, "ver_thumbs"))
    page.ensure_search()
    check(wait_search(page), "поиск со старой версией эмбеддинга завершился")
    row = cat.get_semantic(norm(p))
    check(
        row is not None and row["embedding"] is not None,
        "запись со старой emb_ver пересчитана (эмбеддинг появился)",
    )
    check(
        row is not None and row.get("emb_ver", 0) >= EMBEDDING_VERSION,
        f"emb_ver обновлён до текущей версии (got {row.get('emb_ver') if row else None})",
    )
    page._stop_search()


test_stale_embedding_recomputed()


# --- регрессионный тест: единицы процентов и фильтрация ползунком ------------
def test_slider_filter_and_percent_units():
    """1) pair_pct контроллера хранит косинус 0..1 — отображаться должен как
    проценты (0.90 → «90 %», а не «1 %»). 2) Ползунок «Похожести от» жёстко
    отсекает группы ниже порога и возвращает их при смещении назад."""
    from types import SimpleNamespace

    tmp = tempfile.mkdtemp()
    cat = Catalog(Path(tmp) / "slider.db")
    page = DuplicatesPage(cat, os.path.join(tmp, "thumbs"))

    ctrl = SimpleNamespace(
        pair_pct={("a", "b"): 0.90, ("b", "a"): 0.90,
                  ("c", "d"): 0.50, ("d", "c"): 0.50},
        similar_groups=[["a", "b"], ["c", "d"]],
        stop=lambda: None,
    )
    page._new_ctrl = ctrl
    page._all_similar = [["a", "b"], ["c", "d"]]
    page._info = {
        "a": {"folder": "/x", "size": 1, "mtime": 1},
        "b": {"folder": "/x", "size": 1, "mtime": 1},
        "c": {"folder": "/x", "size": 1, "mtime": 1},
        "d": {"folder": "/x", "size": 1, "mtime": 1},
    }
    # автопоиск при пустом кэше мог запуститься при создании страницы — сбросить флаг
    page.searching = False
    page._was_cancelled = False

    # единицы: косинус 0.90 → 90.0 %, а не 0.9
    pct = page._pair_pct("a", "b")
    check(abs(pct - 90.0) < 0.01, f"pair_pct 0.90 показывается как 90 % (got {pct})")

    # ползунок 89 % (7 бит): группа 90 % видима, группа 50 % отсечена
    page._threshold = 7
    page._recluster()
    check(
        [frozenset(g) for g in page.similar_groups] == [frozenset({"a", "b"})],
        f"ползунок 89 %: осталась только группа ≥ 89 % (got {page.similar_groups})",
    )

    # ползунок 100 % (0 бит): обе группы отсечены
    page._threshold = 0
    page._recluster()
    check(page.similar_groups == [], f"ползунок 100 %: всё отсечено (got {page.similar_groups})")

    # вернуть ползунок на 89 % — группа 90 % восстановилась из мастер-списка
    page._threshold = 7
    page._recluster()
    check(
        [frozenset(g) for g in page.similar_groups] == [frozenset({"a", "b"})],
        f"ползунок обратно на 89 %: группа восстановлена (got {page.similar_groups})",
    )
    page._stop_search()


test_slider_filter_and_percent_units()


# --- регрессионный тест: похожести групп сохраняются в кэш результатов -------
def test_similarity_scores_persisted():
    """Колонка duplicate_cache_groups.similarity: после перезапуска (контроллер
    отсутствует) реальные проценты читаются из БД и фильтруются ползунком."""
    tmp = tempfile.mkdtemp()
    cat = Catalog(Path(tmp) / "scores.db")
    folder = Path(tmp) / "ph"
    folder.mkdir()
    a, b = folder / "a.jpg", folder / "b.jpg"
    for p in (a, b):
        p.write_bytes(b"x")
    cat.sync_folder(str(folder), [
        {"path": str(p), "folder": str(folder), "name": p.name, "size": 1, "mtime": 1}
        for p in (a, b)
    ])
    sig = cat.scope_signature(None)

    cat.save_duplicate_cache(None, 7, True, sig, [], [[str(a), str(b)]], [92.5])
    loaded = cat.load_duplicate_cache(None, 7, True, sig)
    check(loaded is not None and loaded[3] == [92.5],
          f"сохранённая похожесть читается из кэша (got {loaded[3] if loaded else None})")
    # fallback по порогу: None + min_threshold → кэш с порогом ≥ min
    loaded_any = cat.load_duplicate_cache(None, None, True, sig, min_threshold=7)
    check(loaded_any is not None and loaded_any[3] == [92.5],
          "fallback-загрузка (threshold=None) отдаёт кэш с оценками")
    # более строгий порог кэша не может скрыть группы — не отдаётся
    loaded_strict = cat.load_duplicate_cache(None, None, True, sig, min_threshold=8)
    check(loaded_strict is None, "кэш со слишком строгим порогом не подхватывается")

    # «перезапуск приложения»: новая страница без контроллера
    page = DuplicatesPage(cat, os.path.join(tmp, "thumbs2"))
    check(
        [frozenset(g) for g in page.similar_groups] == [frozenset({str(a), str(b)})],
        f"после перезапуска группа загружена из кэша (got {page.similar_groups})",
    )
    check(page._cache_scores.get(str(a)) == 92.5,
          f"похожесть из кэша доступна для показа (got {page._cache_scores})")
    # ползунок 100 % отсекает группу с 92.5 %
    page._threshold = 0
    page._recluster()
    check(page.similar_groups == [], "ползунок 100 %: кэш-группа 92.5 % отсечена")
    page._threshold = 7
    page._recluster()
    check(len(page.similar_groups) == 1, "ползунок 89 %: кэш-группа восстановлена")

    # legacy-кэш без оценок не должен блокировать пересчёт: «Найти» и
    # автозагрузка обязаны запустить поиск заново, чтобы оценки появились
    cat2 = Catalog(Path(tmp) / "legacy.db")
    folder2 = Path(tmp) / "ph2"
    folder2.mkdir()
    c, d = folder2 / "c.jpg", folder2 / "d.jpg"
    for p in (c, d):
        p.write_bytes(b"y")
    cat2.sync_folder(str(folder2), [
        {"path": str(p), "folder": str(folder2), "name": p.name, "size": 1, "mtime": 1}
        for p in (c, d)
    ])
    sig2 = cat2.scope_signature(None)
    cat2.save_duplicate_cache(None, 7, True, sig2, [], [[str(c), str(d)]], None)
    page2_legacy = DuplicatesPage(cat2, os.path.join(tmp, "thumbs3"))
    check(
        page2_legacy._load_cached_results(),
        "legacy-кэш без оценок загружен, чтобы не перезапускать поиск зря",
    )
    check(
        page2_legacy.similar_groups == [],
        "группа без оценки не показывается: ползунок обещает реальную похожесть",
    )
    page2_legacy._stop_search()
    page._stop_search()


test_similarity_scores_persisted()


print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
