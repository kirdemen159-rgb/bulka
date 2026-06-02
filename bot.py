from __future__ import annotations

import html
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import requests

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "bot.sqlite3"
DEFAULT_WELCOME_PHOTO = BASE_DIR / "assets" / "welcome.png"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


load_dotenv(BASE_DIR / "config.env")

BOT_TOKEN = os.getenv("8705394534:AAEg_w9N8fnhLGveM94_2lCwNYA7vQpg8RQ", "").strip()
ADMIN_ID = int(os.getenv("8242468045", "0") or "0")

BOT_NAME = os.getenv("BOT_NAME", "Support Bot").strip()
WELCOME_TEXT = os.getenv(
    "WELCOME_TEXT",
    "Привет! Если у тебя спамблок и ты не можешь написать продавцу напрямую, нажми на кнопку «Связь» и отправь сообщение. Продавец увидит его и ответит тебе как только будет в сети",
).strip()
CONTACT_PROMPT = os.getenv(
    "CONTACT_PROMPT",
    "Напиши свое сообщение. Продавец увидит его как только будет в сети. Чтобы вернуться назад, отправь /cancel.",
).strip()
ADMIN_PREFIX = os.getenv("ADMIN_PREFIX", "Ответ от админа:").strip()

                                                               
LINKS = {
    "FAQ": os.getenv("FAQ_URL", "https://t.me/your_faq_channel").strip(),
    "Отзывы": os.getenv("REVIEWS_URL", "https://t.me/your_reviews_channel").strip(),
    "Мануал Яндекс сплит": os.getenv("MANUAL1_URL", "https://t.me/your_manual_1_channel").strip(),
    "Мануал ВБ частями": os.getenv("MANUAL2_URL", "https://t.me/your_manual_2_channel").strip(),
    "Прайс": os.getenv("PRICE_URL", "https://t.me/your_price_channel").strip(),
    "Траффик": os.getenv("TRAFFIC_URL", "https://t.me/your_traffic_channel").strip(),
}

WELCOME_PHOTO_PATH = Path(os.getenv("WELCOME_PHOTO_PATH", str(DEFAULT_WELCOME_PHOTO))).expanduser()
WELCOME_ANIMATION_PATH = os.getenv("WELCOME_ANIMATION_PATH", "").strip()
WELCOME_MEDIA_URL = os.getenv("WELCOME_MEDIA_URL", "").strip()
WELCOME_MEDIA_TYPE = os.getenv("WELCOME_MEDIA_TYPE", "photo").strip().lower()                       
POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", "50") or "50")

if not BOT_TOKEN:
    print("Ошибка: укажи BOT_TOKEN в .env или переменной окружения.", file=sys.stderr)
    sys.exit(1)

if not ADMIN_ID:
    print("Ошибка: укажи ADMIN_ID в .env или переменной окружения.", file=sys.stderr)
    sys.exit(1)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS states (
                user_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL,
                payload TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS message_map (
                admin_message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                last_seen TEXT NOT NULL
            );
            """
        )


def set_state(user_id: int, state: str, payload: Optional[str] = None) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO states(user_id, state, payload, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                state=excluded.state,
                payload=excluded.payload,
                updated_at=excluded.updated_at
            """,
            (user_id, state, payload, now_iso()),
        )


def clear_state(user_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM states WHERE user_id = ?", (user_id,))


def get_state(user_id: int) -> tuple[Optional[str], Optional[str]]:
    with db() as conn:
        row = conn.execute("SELECT state, payload FROM states WHERE user_id = ?", (user_id,)).fetchone()
    if not row:
        return None, None
    return row["state"], row["payload"]


def save_message_map(admin_message_id: int, user_id: int) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO message_map(admin_message_id, user_id, created_at)
            VALUES (?, ?, ?)
            """,
            (admin_message_id, user_id, now_iso()),
        )


def lookup_user_by_admin_message(admin_message_id: int) -> Optional[int]:
    with db() as conn:
        row = conn.execute(
            "SELECT user_id FROM message_map WHERE admin_message_id = ?",
            (admin_message_id,),
        ).fetchone()
    return int(row["user_id"]) if row else None


def remember_user(user: dict[str, Any]) -> None:
    if not user or user.get("is_bot"):
        return
    with db() as conn:
        conn.execute(
            """
            INSERT INTO users(user_id, username, first_name, last_name, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                last_seen=excluded.last_seen
            """,
            (
                int(user["id"]),
                user.get("username"),
                user.get("first_name"),
                user.get("last_name"),
                now_iso(),
            ),
        )


def api(method: str, data: Optional[dict[str, Any]] = None, files: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{8705394534:AAEg_w9N8fnhLGveM94_2lCwNYA7vQpg8RQ}/{method}"
    max_attempts = 1 if files else int(os.getenv("API_RETRIES", "5") or "5")
    last_error: Optional[Exception] = None

    for attempt in range(1, max_attempts + 1):
        try:
            if files:
                response = requests.post(url, data=data or {}, files=files, timeout=70)
            else:
                response = requests.post(url, json=data or {}, timeout=70)
            payload = response.json()
        except Exception as exc:                
            last_error = exc
            if attempt < max_attempts:
                logger.warning("Сбой Telegram API %s, попытка %s/%s: %s", method, attempt, max_attempts, exc)
                time.sleep(min(2 * attempt, 10))
                continue
            raise TelegramError(f"Telegram API request failed for {method}: {exc}") from exc

        if payload.get("ok"):
            return payload["result"]

        description = payload.get("description", "unknown error")
        error = TelegramError(f"Telegram API error in {method}: {description}")
        last_error = error

                                                                                       
        if response.status_code < 500 or attempt >= max_attempts:
            raise error

        logger.warning("Ошибка Telegram API %s, попытка %s/%s: %s", method, attempt, max_attempts, description)
        time.sleep(min(2 * attempt, 10))

    raise TelegramError(f"Telegram API request failed for {method}: {last_error}")


def answer_callback_query(callback_query_id: str, text: str = "") -> None:
    data: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        data["text"] = text
    api("answerCallbackQuery", data)


def inline_keyboard(rows: list[list[dict[str, str]]]) -> str:
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def main_menu_keyboard() -> str:
    return inline_keyboard(
        [
            [{"text": "Связь", "callback_data": "contact"}],
            [
                {"text": "FAQ", "url": LINKS["FAQ"]},
                {"text": "Отзывы", "url": LINKS["Отзывы"]},
            ],
            [
                {"text": "Мануал 1", "url": LINKS["Мануал Яндекс сплит"]},
                {"text": "Мануал 2", "url": LINKS["Мануал ВБ частями"]},
            ],
            [
                {"text": "Прайс", "url": LINKS["Прайс"]},
                {"text": "Траффик", "url": LINKS["Траффик"]},
            ],
        ]
    )


def reply_keyboard(user_id: int) -> str:
    return inline_keyboard([[{"text": "Ответить", "callback_data": f"reply:{user_id}"}]])


def send_message(chat_id: int, text: str, reply_markup: Optional[str] = None, parse_mode: Optional[str] = "HTML") -> dict[str, Any]:
    data: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        data["parse_mode"] = parse_mode
    if reply_markup:
        data["reply_markup"] = reply_markup
    return api("sendMessage", data)


def send_photo(chat_id: int, photo_path: Path, caption: str, reply_markup: Optional[str] = None) -> dict[str, Any]:
    data: dict[str, Any] = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = reply_markup
    with photo_path.open("rb") as photo:
        return api("sendPhoto", data=data, files={"photo": photo})


def send_animation(chat_id: int, animation_path: Path, caption: str, reply_markup: Optional[str] = None) -> dict[str, Any]:
    data: dict[str, Any] = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = reply_markup
    with animation_path.open("rb") as animation:
        return api("sendAnimation", data=data, files={"animation": animation})


def send_media_by_url(chat_id: int, media_url: str, caption: str, reply_markup: Optional[str] = None) -> dict[str, Any]:
    method = "sendAnimation" if WELCOME_MEDIA_TYPE == "animation" else "sendPhoto"
    key = "animation" if method == "sendAnimation" else "photo"
    data: dict[str, Any] = {
        "chat_id": chat_id,
        key: media_url,
        "caption": caption,
        "parse_mode": "HTML",
    }
    if reply_markup:
        data["reply_markup"] = reply_markup
    return api(method, data)


def copy_message(to_chat_id: int, from_chat_id: int, message_id: int, caption: Optional[str] = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "chat_id": to_chat_id,
        "from_chat_id": from_chat_id,
        "message_id": message_id,
    }
    if caption is not None:
        data["caption"] = caption
        data["parse_mode"] = "HTML"
    return api("copyMessage", data)


def user_label(user: dict[str, Any]) -> str:
    user_id = int(user["id"])
    first = user.get("first_name") or ""
    last = user.get("last_name") or ""
    username = user.get("username")
    full_name = " ".join(part for part in [first, last] if part).strip() or "без имени"
    username_part = f"@{username}" if username else "юзернейм скрыт"
    return f"{html.escape(full_name)} · {html.escape(username_part)} · ID <code>{user_id}</code> · <a href=\"tg://user?id={user_id}\">профиль</a>"


def send_welcome(chat_id: int) -> None:
    text = f"<b>{html.escape(BOT_NAME)}</b>\n\n{html.escape(WELCOME_TEXT)}"
    markup = main_menu_keyboard()

    try:
        if WELCOME_MEDIA_URL:
            send_media_by_url(chat_id, WELCOME_MEDIA_URL, text, markup)
            return

        if WELCOME_ANIMATION_PATH:
            animation_path = Path(WELCOME_ANIMATION_PATH).expanduser()
            if animation_path.exists():
                send_animation(chat_id, animation_path, text, markup)
                return

        if WELCOME_PHOTO_PATH.exists():
            send_photo(chat_id, WELCOME_PHOTO_PATH, text, markup)
            return
    except TelegramError as exc:
        logger.warning("Не удалось отправить медиа, отправляю обычный текст: %s", exc)

    send_message(chat_id, text, markup)


def notify_admin_about_user_message(message: dict[str, Any]) -> None:
    user = message["from"]
    user_id = int(user["id"])
    chat_id = int(message["chat"]["id"])
    message_id = int(message["message_id"])

    text_preview = message.get("text") or message.get("caption") or "медиа/файл без текста"
    if len(text_preview) > 800:
        text_preview = text_preview[:800] + "…"

    admin_text = (
        "<b>Новое сообщение через бота</b>\n\n"
        f"<b>Пользователь:</b> {user_label(user)}\n"
        f"<b>Текст:</b> {html.escape(text_preview)}\n\n"
        "Можно нажать <b>«Ответить»</b> или просто ответить на это уведомление в Telegram."
    )

    sent = send_message(ADMIN_ID, admin_text, reply_keyboard(user_id))
    save_message_map(int(sent["message_id"]), user_id)

    try:
        copied = copy_message(ADMIN_ID, chat_id, message_id)
        save_message_map(int(copied["message_id"]), user_id)
    except TelegramError as exc:
        logger.warning("Не удалось скопировать исходное сообщение админу: %s", exc)

    send_message(chat_id, "Сообщение отправлено продавцу. Он сможет ответить тебе прямо здесь.")


def deliver_admin_reply(user_id: int, admin_message: dict[str, Any]) -> None:
    admin_chat_id = int(admin_message["chat"]["id"])
    admin_message_id = int(admin_message["message_id"])
    text = admin_message.get("text")

    if text:
        safe = html.escape(text)
        send_message(user_id, f"<b>{html.escape(ADMIN_PREFIX)}</b>\n\n{safe}")
    else:
        try:
            send_message(user_id, f"<b>{html.escape(ADMIN_PREFIX)}</b>")
            copy_message(user_id, admin_chat_id, admin_message_id)
        except TelegramError:
                                                                                          
            copy_message(user_id, admin_chat_id, admin_message_id)

    send_message(ADMIN_ID, "Ответ отправлен пользователю.")


def handle_admin_message(message: dict[str, Any]) -> None:
    chat_id = int(message["chat"]["id"])
    text = message.get("text", "")

    if text.startswith("/start") or text.startswith("/menu"):
        clear_state(chat_id)
        send_welcome(chat_id)
        send_message(
            chat_id,
            "<b>Админ-подсказка</b>\n\n"
            "Пользователи увидят это же меню. Когда кто-то нажмёт <b>«Связь»</b> и напишет сообщение, оно придёт сюда.\n\n"
            "Ответить можно кнопкой <b>«Ответить»</b>, обычным reply на уведомление или командой <code>/reply USER_ID текст ответа</code>.",
        )
        return

    if text.startswith("/help"):
        send_message(
            chat_id,
            "<b>Админ-панель бота</b>\n\n"
            "Как отвечать пользователям:\n"
            "1. Нажми кнопку <b>«Ответить»</b> под уведомлением и отправь ответ.\n"
            "2. Или ответь обычным reply на уведомление от бота.\n"
            "3. Или используй команду: <code>/reply USER_ID текст ответа</code>.\n\n"
            "Команда <code>/id</code> покажет твой Telegram ID.",
        )
        return

    if text.startswith("/id"):
        send_message(chat_id, f"Твой ID: <code>{chat_id}</code>")
        return

    if text.startswith("/reply"):
        parts = text.split(maxsplit=2)
        if len(parts) < 3 or not parts[1].isdigit():
            send_message(chat_id, "Формат: <code>/reply USER_ID текст ответа</code>")
            return
        user_id = int(parts[1])
        reply_text = parts[2].strip()
        fake_message = dict(message)
        fake_message["text"] = reply_text
        deliver_admin_reply(user_id, fake_message)
        return

    state, payload = get_state(chat_id)
    if state == "admin_reply" and payload and payload.isdigit():
        user_id = int(payload)
        deliver_admin_reply(user_id, message)
        clear_state(chat_id)
        return

    reply_to = message.get("reply_to_message")
    if reply_to:
        mapped_user_id = lookup_user_by_admin_message(int(reply_to["message_id"]))
        if mapped_user_id:
            deliver_admin_reply(mapped_user_id, message)
            return

    send_message(
        chat_id,
        "Я не понял, кому отправить это сообщение. Нажми <b>«Ответить»</b> под уведомлением пользователя, ответь reply на уведомление или используй <code>/reply USER_ID текст</code>.",
    )


def handle_user_message(message: dict[str, Any]) -> None:
    chat_id = int(message["chat"]["id"])
    user = message.get("from", {})
    remember_user(user)

    text = message.get("text", "")

    if text.startswith("/start") or text.startswith("/menu"):
        clear_state(chat_id)
        send_welcome(chat_id)
        return

    if text.startswith("/cancel"):
        clear_state(chat_id)
        send_message(chat_id, "Режим связи выключен. Чтобы снова написать админу, нажми «Связь» в меню /start.")
        return

    state, _ = get_state(chat_id)
    if state == "contact_active":
        notify_admin_about_user_message(message)
        return

    send_message(
        chat_id,
        "Чтобы написать админу, нажми /start, затем кнопку <b>«Связь»</b>.",
    )


def handle_callback(callback: dict[str, Any]) -> None:
    callback_id = callback["id"]
    data = callback.get("data", "")
    message = callback.get("message", {})
    from_user = callback.get("from", {})
    user_id = int(from_user["id"])
    chat_id = int(message.get("chat", {}).get("id", user_id))

    remember_user(from_user)

    if data == "contact":
        set_state(user_id, "contact_active")
        answer_callback_query(callback_id, "Можно писать сообщение")
        send_message(chat_id, html.escape(CONTACT_PROMPT))
        return

    if data.startswith("reply:"):
        if user_id != ADMIN_ID:
            answer_callback_query(callback_id, "Эта кнопка доступна только админу")
            return
        target = data.split(":", 1)[1]
        if not target.isdigit():
            answer_callback_query(callback_id, "Ошибка ID")
            return
        set_state(ADMIN_ID, "admin_reply", target)
        answer_callback_query(callback_id, "Напиши ответ следующим сообщением")
        send_message(ADMIN_ID, f"Напиши ответ пользователю <code>{target}</code> следующим сообщением.")
        return

    answer_callback_query(callback_id)


def handle_update(update: dict[str, Any]) -> None:
    try:
        if "callback_query" in update:
            handle_callback(update["callback_query"])
            return

        if "message" in update:
            message = update["message"]
            chat_id = int(message["chat"]["id"])
            if chat_id == ADMIN_ID:
                handle_admin_message(message)
            else:
                handle_user_message(message)
            return
    except TelegramError as exc:
        logger.exception("Ошибка Telegram API при обработке update_id=%s: %s", update.get("update_id"), exc)
    except Exception as exc:                
        logger.exception("Неожиданная ошибка при обработке update_id=%s: %s", update.get("update_id"), exc)


def set_bot_commands() -> None:
    commands = [
        {"command": "start", "description": "Открыть меню"},
        {"command": "menu", "description": "Показать меню"},
        {"command": "cancel", "description": "Отменить связь"},
        {"command": "id", "description": "Показать мой ID"},
    ]
    api("setMyCommands", {"commands": commands})


def poll() -> None:
    offset: Optional[int] = None
    logger.info("Бот запущен, начинаю polling")

    if os.getenv("REGISTER_COMMANDS", "0").strip() == "1":
        try:
            set_bot_commands()
        except TelegramError as exc:
            logger.warning("Не удалось зарегистрировать команды, продолжаю работу без этого: %s", exc)

    while True:
        try:
            params: dict[str, Any] = {
                "timeout": POLL_TIMEOUT,
                "allowed_updates": ["message", "callback_query"],
            }
            if offset is not None:
                params["offset"] = offset

            updates = api("getUpdates", params)
            if updates:
                logger.info("Получено updates: %s", len(updates))
            for update in updates:
                offset = int(update["update_id"]) + 1
                handle_update(update)
        except TelegramError as exc:
            logger.warning("Ошибка polling: %s", exc)
            time.sleep(5)
        except KeyboardInterrupt:
            logger.info("Остановка по Ctrl+C")
            break
        except Exception as exc:                
            logger.exception("Неожиданная ошибка polling: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    init_db()
    poll()
