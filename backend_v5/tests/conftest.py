import os
from pathlib import Path
import tempfile

_TMP = tempfile.TemporaryDirectory(prefix="drn_api_test_")
_DB = Path(_TMP.name) / "bot_usage.sqlite3"
_DB.touch()
os.environ.setdefault("TELEGRAM_BOT_TOKEN","123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
os.environ.setdefault("BOT_TOKEN","123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
os.environ.setdefault("ADMIN_ID","987654321")
os.environ.setdefault("ADMIN_PASSWORD","test-admin-password")
os.environ["DB_PATH"]=str(_DB)
os.environ["DRN_DATA_DIR"]=_TMP.name
os.environ["DRN_ENV_FILE"]=""
