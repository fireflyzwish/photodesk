import logging
import os
from pathlib import Path

# логирование в файл (для диагностики на стороне пользователя)
_log_dir = Path(os.environ.get("PHOTODESK_HOME", Path.home() / ".photodesk"))
_log_dir.mkdir(parents=True, exist_ok=True)
_handler = logging.FileHandler(_log_dir / "photodesk.log", encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler])
logging.getLogger("PIL").setLevel(logging.WARNING)
# RuntimeWarning из libshiboken (переполнение int32) тоже попадает в лог —
# иначе он виден только в консоли и теряется.
logging.captureWarnings(True)