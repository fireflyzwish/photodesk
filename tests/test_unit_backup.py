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