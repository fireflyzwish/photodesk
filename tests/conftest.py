import pytest


@pytest.fixture(autouse=True)
def _isolate_settings(tmp_path, monkeypatch):
    """Не трогать пользовательский photodesk.ini: у каждого теста свой файл."""
    monkeypatch.setenv("PHOTODESK_CONFIG", str(tmp_path / "photodesk.ini"))
    yield
