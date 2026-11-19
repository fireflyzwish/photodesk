import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog import Catalog
from PIL import Image

ok = True


def check(cond, name):
    global ok
    print(("PASS" if cond else "FAIL"), name, flush=True)
    if not cond:
        ok = False


tmp = Path(tempfile.mkdtemp(prefix="pd_sub_"))
src = tmp / "root"
(src / "child1" / "deep").mkdir(parents=True)
(src / "child2").mkdir()
(src / "empty").mkdir()


def make(p, c):
    Image.new("RGB", (16, 12), c).save(p, "JPEG")


make(src / "top.jpg", (1, 1, 1))
make(src / "child1" / "c1.jpg", (2, 2, 2))
make(src / "child1" / "deep" / "d.jpg", (3, 3, 3))
make(src / "child2" / "c2.jpg", (4, 4, 4))

cat = Catalog(tmp / "c.db")
for root, _dirs, files in os.walk(src):
    folder = os.path.normpath(root)
    photos = []
    for f in files:
        p = os.path.join(root, f)
        st = os.stat(p)
        photos.append({"path": os.path.normpath(p), "folder": folder, "name": f,
                       "size": st.st_size, "mtime": int(st.st_mtime)})
    cat.sync_folder(folder, photos)
    cat.replace_root_scan(folder, {folder: len(photos)})

# child1 содержит своё c1.jpg и deep/d.jpg → счётчик поддеревья = 2.
subs = {s["path"]: s["count"] for s in cat.subfolder_counts(str(src))}
check(subs.get(str(src / "child1")) == 2, f"child1 subtree=2 (got {subs})")
check(subs.get(str(src / "child2")) == 1, f"child2 subtree=1 (got {subs})")
check(str(src / "empty") not in subs, "empty subfolder omitted")

# подсчёт поддеревья — через LIKE с ESCAPE '!'
from app.catalog import _like_prefix

conn = cat._conn()
deep_n = conn.execute(
    "SELECT COUNT(*) AS n FROM photos WHERE folder=? OR folder LIKE ? ESCAPE '!'",
    (str(src / "child1"), _like_prefix(str(src / "child1"))),
).fetchone()["n"]
conn.close()
check(deep_n == 2, f"child1 subtree (LIKE) = 2 (got {deep_n})")

# folder_counts_by_path
fc = cat.folder_counts_by_path([str(src / "child1"), str(src / "nope")])
check(fc.get(str(src / "child1")) == 1, f"folder_counts_by_path direct (got {fc})")

# remove_photo updates counter
thumbless = src / "child2" / "c2.jpg"
cat.remove_photo(str(thumbless))
check(not cat.get_photos(str(src / "child2")), "remove_photo удалена")
n = cat.folder_counts_by_path([str(src / "child2")]).get(str(src / "child2"), 0)
check(n == 0, f"счётчик child2 обнулён (got {n})")

print("ALL OK" if ok else "FAILURES", flush=True)
sys.exit(0 if ok else 1)
