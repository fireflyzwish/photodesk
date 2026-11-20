"""Unit-тесты BackupService (T4.1)."""

from pathlib import Path

import PySide6.QtCore
from app.backup_service import BackupService
from app.catalog import Catalog


def test_backup_service_calls_catalog_backup(tmp_path: Path):
    db = tmp_path / "t.db"
    sim = tmp_path / "similarity" / "s.db"
    cat = Catalog(db, similarity_path=sim)
    svc = BackupService(cat)
    svc.backup_now()
    svc.wait(10.0)
    # проверяем результат по файловой системе (сигнал может не дойти без exec())
    backups = list((tmp_path / "backups").glob("*.db")) if (tmp_path / "backups").exists() else []
    # catalog.backup() кладёт в data_dir/backups; data_dir = tmp_path
    backup_dir = tmp_path / "backups"
    assert backup_dir.exists(), "папка backups не создана"
    files = list(backup_dir.glob("*.db"))
    assert files, "файл бэкапа не создан"
    assert files[0].stat().st_size > 0

def test_backup_rotation_keeps_newest_pairs(tmp_path: Path):
    cat = Catalog(tmp_path / "t.db", similarity_path=tmp_path / "similarity" / "s.db")
    base = tmp_path / "backups"
    base.mkdir(exist_ok=True)
    # Catalog создал бэкап при открытии — тест работает только со своими файлами
    for existing in base.iterdir():
        if existing.is_file():
            existing.unlink()
    stamps = []
    for i in range(12):
        stamp = f"20260101_{i:06d}"
        stamps.append(stamp)
        for kind in ("catalog", "similarity"):
            path = base / f"{kind}_{stamp}.db"
            path.write_bytes(b"x")
            import os
            os.utime(path, (1000 + i, 1000 + i))
    (base / "notes.txt").write_text("не трогать")
    (base / "catalog_manual.db").write_bytes(b"x")

    assert cat.rotate_backups(5, base) == 7
    left = sorted(p.name for p in base.glob("catalog_2026*.db"))
    assert left == [f"catalog_{s}.db" for s in stamps[-5:]]
    for stamp in stamps[-5:]:
        assert (base / f"similarity_{stamp}.db").exists()
    assert (base / "notes.txt").exists()
    assert (base / "catalog_manual.db").exists()

    # keep=0 — отключаем ротацию
    assert cat.rotate_backups(0, base) == 0
    assert len(list(base.glob("catalog_2026*.db"))) == 5


def test_backup_service_passes_keep_count(tmp_path: Path):
    cat = Catalog(tmp_path / "t.db", similarity_path=tmp_path / "similarity" / "s.db")
    keeps: list[int] = []
    cat.backup = lambda keep=10: keeps.append(keep) or "fake.db"  # type: ignore[method-assign]
    svc = BackupService(cat, keep=3)
    svc.backup_now()
    svc.wait(10.0)
    assert keeps == [3]


def test_backup_rotates_automatically(tmp_path: Path):
    import os

    cat = Catalog(tmp_path / "t.db", similarity_path=tmp_path / "similarity" / "s.db")
    base = tmp_path / "backups"
    base.mkdir(exist_ok=True)
    for existing in base.iterdir():
        if existing.is_file():
            existing.unlink()
    for i in range(12):
        stamp = f"20260101_{i:06d}"
        for kind in ("catalog", "similarity"):
            path = base / f"{kind}_{stamp}.db"
            path.write_bytes(b"x")
            os.utime(path, (1000 + i, 1000 + i))

    made = cat.backup(keep=3)
    assert Path(made).exists()
    left = list(base.glob("catalog_20*.db"))
    assert len(left) == 3
    assert Path(made) in left
