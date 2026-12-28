import os
from pathlib import Path

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TEACHER_ID = int(os.getenv("TEACHER_ID", "0"))

# Если на Railway подключён Volume (например, /data), база сохранится там.
# Локально файл создастся рядом со скриптом.
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent))
DB_PATH = DATA_DIR / "users.sqlite3"
