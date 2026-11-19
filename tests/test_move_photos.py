"""Регрессия BUG-2: move_photos устойчив к variations формы пути (регистр,
8.3 ↔ длинное имя) и идемпотентен при повторном вызове."""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog import Catalog  # noqa: E402
from PIL import Image  # noqa: E402

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


def make(path, color=(10, 20, 30)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), color).save(path, "JPEG", quality=90)


tmp = Path(tempfile.mkdtemp(prefix="pd_move_"))
src_dir = tmp / "src"
dst_dir = tmp / "dst"
dst_dir.mkdir()
f1 = src_dir / "a.jpg"
f2 = src_dir / "b.jpg"
make(f1)
make(f2)

cat = Catalog(tmp / "catalog.db")


def insert(path):
    st = path.stat()
    conn = cat._conn()
    conn.execute(
        "INSERT OR REPLACE INTO photos(path,folder,name,size,mtime) VALUES(?,?,?,?,?)",
        (os.path.normpath(str(path)), os.path.normpath(str(path.parent)),
         path.name, int(st.st_size), int(st.st_mtime)),
    )
    conn.execute(
        "INSERT OR IGNORE INTO folders(path,name,photo_count) VALUES(?,?,0)",
        (os.path.normpath(str(path.parent)), path.parent.name),
    )
    conn.commit()
    conn.close()


insert(f1)
insert(f2)

# 1) базовый перенос: строка переезжает, счётчики пересчитываются
f1.rename(dst_dir / "a.jpg")
f1_new = dst_dir / "a.jpg"
cat.move_photos([(str(f1), str(f1_new))])
rows = cat.get_photos(str(dst_dir))
check(
    any(os.path.normpath(r["path"]) == os.path.normpath(str(f1_new)) for r in rows),
    "перенос: строка в целевой папке",
)
check(
    all(os.path.normpath(r["path"]) != os.path.normpath(str(f1)) for r in cat.get_photos(str(src_dir))),
    "перенос: строки нет в папке-источнике",
)

# 2) регистр пути не мешает найти строку (drive letter / имя в другом регистре)
f2.rename(dst_dir / "b.jpg")
f2_new = dst_dir / "b.jpg"
swapped = os.path.normpath(str(f2)).swapcase()
check(swapped != os.path.normpath(str(f2)), "смоделирован другой регистр пути")
cat.move_photos([(swapped, str(f2_new))])
rows_b = [
    r for r in cat.get_photos(str(dst_dir))
    if os.path.basename(r["path"]).lower() == "b.jpg"
]
check(len(rows_b) == 1, f"регистр: строка найдена и перенесена (got {len(rows_b)})")
check(
    bool(rows_b) and rows_b[0]["size"] > 0,
    "регистр: size не затёрся нулём",
)

# 3) идемпотентность: повторный вызов с теми же путями не создаёт дублей
cat.move_photos([(str(f2), str(f2_new))])
rows_b2 = [
    r for r in cat.get_photos(str(dst_dir))
    if os.path.basename(r["path"]).lower() == "b.jpg"
]
check(len(rows_b2) == 1, f"повторный вызов без дублей (got {len(rows_b2)})")
check(
    rows_b2 and rows_b2[0]["size"] > 0,
    "повторный вызов не затирает size нулём",
)

# 4) пост-проверка: после записи всё на месте
check(cat._missing_moved([(str(f2), str(f2_new))]) == [], "пост-проверка: пусто = ок")

# 5) перенос несуществующей строки не падает и добавляет минимальную строку
ghost = tmp / "ghost.jpg"
cat.move_photos([(str(tmp / "nope.jpg"), str(ghost))])
rows_g = [
    r for r in cat.get_photos(str(tmp))
    if os.path.basename(r["path"]).lower() == "ghost.jpg"
]
check(len(rows_g) == 1, "несуществующая строка добавляется минимальной")

# 6) возврат закэшированных миниатюр при переносе
tfile = tmp / "t.jpg"
make(tfile)
insert(tfile)
thumb_path = tmp / "t_thumb.jpg"
conn = cat._conn()
conn.execute(
    "UPDATE photos SET thumb=? WHERE path=?",
    (str(thumb_path), os.path.normpath(str(tfile))),
)
conn.commit()
conn.close()
tfile.rename(tmp / "t2.jpg")
returned = cat.move_photos([(str(tfile), str(tmp / "t2.jpg"))])
check(
    isinstance(returned, list) and len(returned) == 1
    and returned[0][1] == str(thumb_path),
    f"move_photos возвращает закэшированную миниатюру (got {returned})",
)

print("ALL OK" if ok else "SOME FAILED", flush=True)
sys.exit(0 if ok else 1)
