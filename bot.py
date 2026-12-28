"""Telegram-бот репетитора. Python 3.10+, без сторонних библиотек."""

import json
import logging
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from config import BOT_TOKEN, DB_PATH, TEACHER_ID

from config import BOT_TOKEN, TEACHER_ID

ROOT = Path(__file__).resolve().parent
MATERIALS = ROOT / "materials"
TEACHER_NAME = "Ксения Маринова"
KINDS = (
    ("material", "Материал к уроку"),
    ("homework", "Домашнее задание"),
    ("answers", "Ответы на ДЗ"),
    ("tables", "Дополнительные таблицы"),
)
MAX_FILE_SIZE = 50 * 1024 * 1024
LOG = logging.getLogger("bot")


def normalize_name(value):
    return " ".join(value.split())


def valid_name(value):
    parts = value.split()
    return len(parts) == 2 and all(
        re.fullmatch(r"[А-Яа-яЁёA-Za-z]+(?:-[А-Яа-яЁёA-Za-z]+)*", part)
        and len(part) >= 2 for part in parts
    ) and len(value) <= 100


def is_teacher(user_id, name):
    return (
        isinstance(TEACHER_ID, int) and TEACHER_ID > 0
        and user_id == TEACHER_ID
        and normalize_name(name).casefold() == TEACHER_NAME.casefold()
    )


def allowed_kinds(teacher):
    return [(kind, title) for kind, title in KINDS if teacher or kind != "answers"]


def load_catalog():
    catalog = json.loads((ROOT / "catalog.json").read_text(encoding="utf-8-sig"))
    seen = set()
    for key, section in catalog.items():
        if not re.fullmatch(r"[a-z0-9_]{1,20}", key):
            raise ValueError("Некорректный ID раздела в catalog.json")
        for lesson in section["lessons"]:
            ident = lesson["id"]
            if not re.fullmatch(r"[a-z0-9_]{1,20}", ident) or ident in seen:
                raise ValueError("ID уроков должны быть уникальными и содержать a-z, 0-9, _")
            seen.add(ident)
    return catalog


def lesson_index(catalog):
    return {
        lesson["id"]: (section_key, lesson["title"])
        for section_key, section in catalog.items()
        for lesson in section["lessons"]
    }


def list_files(lesson_id, kind):
    # ID берётся только из проверенного каталога, категория из KINDS.
    folder = MATERIALS / lesson_id / kind
    if not folder.is_dir():
        return []
    return sorted(
        (p for p in folder.iterdir()
         if p.is_file() and not p.is_symlink() and not p.name.startswith(".")),
        key=lambda p: p.name.casefold(),
    )


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, params=None, document=None):
        params = params or {}
        if document is None:
            data = urllib.parse.urlencode({
                key: json.dumps(value, ensure_ascii=False)
                if isinstance(value, (dict, list, bool)) else value
                for key, value in params.items()
            }).encode("utf-8")
            content_type = "application/x-www-form-urlencoded"
        else:
            boundary = uuid.uuid4().hex
            chunks = []
            for key, value in params.items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\""
                    f"\r\n\r\n{value}\r\n".encode("utf-8")
                )
            filename = document.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"document\"; "
                f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                .encode("utf-8")
            )
            chunks.extend([document.read_bytes(), f"\r\n--{boundary}--\r\n".encode()])
            data = b"".join(chunks)
            content_type = f"multipart/form-data; boundary={boundary}"
        request = urllib.request.Request(
            self.base + method, data=data, headers={"Content-Type": content_type}
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=70) as response:
                    result = json.load(response)
            except urllib.error.HTTPError as error:
                try:
                    result = json.loads(error.read())
                except (ValueError, UnicodeError):
                    raise TelegramError(f"HTTP {error.code}") from None
            except (urllib.error.URLError, TimeoutError, OSError):
                # Не выводим URL исключения, поскольку он содержит токен.
                raise TelegramError("Ошибка соединения с Telegram") from None
            if result.get("ok"):
                return result["result"]
            if result.get("error_code") == 429 and attempt < 3:
                time.sleep(max(1, int(result.get("parameters", {}).get("retry_after", 1))))
                continue
            raise TelegramError(result.get("description", "Ошибка Telegram"))

    def message(self, chat_id, text, rows=None):
        params = {"chat_id": chat_id, "text": text}
        if rows is not None:
            params["reply_markup"] = {"inline_keyboard": rows}
        return self.call("sendMessage", params)


def button(label, data):
    return {"text": label, "callback_data": data}


class Bot:
    def __init__(self, api, catalog, db):
        self.api = api
        self.catalog = catalog
        self.lessons = lesson_index(catalog)
        self.db = db
        self.waiting = set()
        db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        db.commit()

    def name(self, user_id):
        row = self.db.execute("SELECT name FROM users WHERE id = ?", (user_id,)).fetchone()
        return row[0] if row else None

    def main_menu(self, chat_id, name):
        rows = [[button(section["title"], "s:" + key)] for key, section in self.catalog.items()]
        self.api.message(chat_id, f"{name}, выберите раздел.", rows)

    def handle_message(self, message):
        chat = message["chat"]
        if chat.get("type") != "private":
            return
        user_id = message["from"]["id"]
        chat_id = chat["id"]
        text = (message.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if command == "/id":
            self.api.message(chat_id, f"Ваш Telegram ID: {user_id}")
        elif command in ("/start", "/menu"):
            name = self.name(user_id)
            if name:
                self.waiting.discard(user_id)
                self.main_menu(chat_id, name)
            else:
                self.waiting.add(user_id)
                self.api.message(chat_id, "Введите имя и фамилию, например Анна Иванова.")
        elif command == "/login":
            self.waiting.add(user_id)
            self.api.message(chat_id, "Введите имя и фамилию заново.")
        elif command == "/help":
            self.api.message(chat_id, "/start или /menu — разделы\n/login — изменить имя\n/id — узнать Telegram ID")
        elif command:
            self.api.message(chat_id, "Используйте /start или /help.")
        elif user_id in self.waiting or not self.name(user_id):
            name = normalize_name(text)
            if not valid_name(name):
                self.waiting.add(user_id)
                self.api.message(chat_id, "Введите два слова — имя и фамилию, например Анна Иванова.")
                return
            if user_id == TEACHER_ID and not is_teacher(user_id, name):
                self.waiting.add(user_id)
                self.api.message(chat_id, f"Для доступа репетитора введите имя {TEACHER_NAME}.")
                return
            self.db.execute(
                "INSERT INTO users (id, name) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET name = excluded.name", (user_id, name)
            )
            self.db.commit()
            self.waiting.discard(user_id)
            self.main_menu(chat_id, name)
        else:
            self.main_menu(chat_id, self.name(user_id))

    def send_lesson(self, chat_id, lesson_id, teacher):
        title = self.lessons[lesson_id][1]
        self.api.message(chat_id, title)
        found = False
        for kind, label in allowed_kinds(teacher):
            for path in list_files(lesson_id, kind):
                found = True
                try:
                    if path.stat().st_size > MAX_FILE_SIZE:
                        self.api.message(chat_id, f"Файл «{path.name}» превышает лимит 50 МБ.")
                        continue
                    self.api.call("sendDocument", {"chat_id": chat_id, "caption": label}, path)
                except (TelegramError, OSError) as error:
                    LOG.warning("Не удалось отправить файл: %s", error)
                    self.api.message(chat_id, f"Не удалось отправить «{path.name}». Попробуйте позже.")
        if not found:
            self.api.message(chat_id, "Для этого урока пока нет доступных файлов.")

    def handle_callback(self, query):
        user_id = query["from"]["id"]
        message = query.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") != "private" or chat.get("id") != user_id:
            self.api.call("answerCallbackQuery", {"callback_query_id": query["id"]})
            return
        self.api.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        chat_id = chat["id"]
        name = self.name(user_id)
        if not name or user_id in self.waiting:
            self.api.message(chat_id, "Сначала войдите через /start.")
            return
        data = query.get("data", "")
        if data == "home":
            self.main_menu(chat_id, name)
        elif data.startswith("s:") and data[2:] in self.catalog:
            section = self.catalog[data[2:]]
            rows = [[button(lesson["title"], "l:" + lesson["id"])] for lesson in section["lessons"]]
            rows.append([button("Назад", "home")])
            text = section["title"] if section["lessons"] else section["title"] + "\nУроки пока не добавлены."
            self.api.message(chat_id, text, rows)
        elif data.startswith("l:") and data[2:] in self.lessons:
            lesson_id = data[2:]
            # Права вычисляются заново при каждом нажатии.
            self.send_lesson(chat_id, lesson_id, is_teacher(user_id, name))
            section_key = self.lessons[lesson_id][0]
            self.api.message(chat_id, "Выберите следующий урок или вернитесь в меню.", [
                [button("К урокам раздела", "s:" + section_key)],
                [button("В главное меню", "home")],
            ])

    def handle(self, update):
        if "message" in update:
            self.handle_message(update["message"])
        elif "callback_query" in update:
            self.handle_callback(update["callback_query"])


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not BOT_TOKEN or not isinstance(TEACHER_ID, int) or TEACHER_ID < 0:
        raise SystemExit("Заполните BOT_TOKEN и TEACHER_ID в config.py.")
    if TEACHER_ID == 0:
        LOG.warning("ID репетитора не задан. Узнайте его командой /id и перезапустите бота.")
    catalog = load_catalog()
    api = Telegram(BOT_TOKEN)
    # Проверяем токен и убираем старый webhook, сохраняя ожидающие сообщения.
    try:
        info = api.call("getMe")
        api.call("deleteWebhook", {"drop_pending_updates": False})
    except TelegramError as error:
        raise SystemExit(f"Не удалось подключить бота: {error}") from None
    LOG.info("Бот @%s запущен", info.get("username", ""))
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)

    bot = Bot(api, catalog, db)
    offset = 0
    try:
        while True:
            try:
                updates = api.call("getUpdates", {
                    "offset": offset, "timeout": 50,
                    "allowed_updates": ["message", "callback_query"],
                })
            except TelegramError as error:
                LOG.warning("Ошибка получения обновлений: %s", error)
                time.sleep(5)
                continue
            for update in updates:
                try:
                    bot.handle(update)
                except Exception as error:
                    LOG.error("Ошибка обработки обновления (%s)", type(error).__name__)
                offset = update["update_id"] + 1
    except KeyboardInterrupt:
        LOG.info("Бот остановлен")
    finally:
        db.close()


if __name__ == "__main__":
    main()
