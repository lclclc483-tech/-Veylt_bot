import asyncio
import html
import io
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    PreCheckoutQuery,
)
from dotenv import load_dotenv

load_dotenv()

# Токен главного бота от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "9006180139:AAHKc7QzzI69VkQrpMSKBGv9_XckzPdrE7s").strip()
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в .env или переменных окружения")

# ID отдельного ТГ-канала для архива всех медиа (бот должен быть админом с правом публикации)
raw_channel_id = os.getenv("ARCHIVE_CHANNEL_ID", "-1005930391059").strip()
ARCHIVE_CHANNEL_ID: int | None = int(raw_channel_id) if raw_channel_id else None

# ID главных администраторов через запятую в .env
raw_admin_ids = os.getenv("ADMIN_IDS", "6308727093").strip()
ADMIN_IDS: set[int] = {
    int(x.strip()) for x in raw_admin_ids.split(",") if x.strip().isdigit()
}

# Путь к приветственному фото
WELCOME_PHOTO_PATH = os.getenv("WELCOME_PHOTO_PATH", "welcome.jpg").strip()

# Путь к базе SQLite (при наличии /app/data хранит там, иначе в текущей папке)
default_db_path = "/app/data/business_logs.db" if os.path.isdir("/app/data") else "business_logs.db"
DB_PATH = os.getenv("DB_PATH", default_db_path).strip() or "business_logs.db"
db_dir = os.path.dirname(DB_PATH)
if db_dir:
    os.makedirs(db_dir, exist_ok=True)

# Настройки триала, тарифов (в Telegram Stars, валюта XTR) и партнёрки (30% звёзд)
TRIAL_DAYS = 3
DEFAULT_TARIFFS = {
    "7": {"days": 7, "price_stars": 50, "title": "7 дней"},
    "30": {"days": 30, "price_stars": 150, "title": "30 дней"},
    "90": {"days": 90, "price_stars": 350, "title": "90 дней"},
}

PARTNER_SHARE_PERCENT = 30

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
bot_username = ""

# Запущенные задачи ботов-копий: token -> Task
running_clone_tasks: dict[str, asyncio.Task] = {}

# Состояния по ключу (bot_key, user_id), где bot_key = "main" или bot_username копии
waiting_for_broadcast: set[tuple[str, int]] = set()
waiting_for_gift: set[tuple[str, int]] = set()
waiting_for_price_tariff: dict[tuple[str, int], str] = {}
waiting_for_chat_search: dict[tuple[str, int], tuple[int, int]] = {}
waiting_for_clone_token: set[int] = set()

# --- БАЗА ДАННЫХ (SQLite) ---
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    joined_at TEXT,
    source_bot TEXT DEFAULT 'main'
)
""")

cursor.execute("PRAGMA table_info(users)")
if "source_bot" not in {row[1] for row in cursor.fetchall()}:
    cursor.execute("ALTER TABLE users ADD COLUMN source_bot TEXT DEFAULT 'main'")

cursor.execute("""
CREATE TABLE IF NOT EXISTS tariff_prices (
    tariff_key TEXT PRIMARY KEY,
    price_stars INTEGER
)
""")

for _key, _info in DEFAULT_TARIFFS.items():
    cursor.execute(
        "INSERT OR IGNORE INTO tariff_prices (tariff_key, price_stars) VALUES (?, ?)",
        (_key, _info["price_stars"]),
    )

cursor.execute("""
CREATE TABLE IF NOT EXISTS messages (
    connection_id TEXT,
    chat_id INTEGER,
    message_id INTEGER,
    sender_name TEXT,
    sender_username TEXT,
    text TEXT,
    media_type TEXT,
    file_id TEXT,
    PRIMARY KEY (connection_id, chat_id, message_id)
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS chat_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER,
    connection_id TEXT,
    chat_id INTEGER,
    chat_title TEXT,
    peer_label TEXT,
    sender_label TEXT,
    recipient_label TEXT,
    message_id INTEGER,
    text TEXT,
    media_type TEXT,
    file_id TEXT,
    created_at TEXT,
    is_archived INTEGER DEFAULT 0,
    source_bot TEXT DEFAULT 'main'
)
""")

cursor.execute("PRAGMA table_info(chat_history)")
_ch_cols = {row[1] for row in cursor.fetchall()}
if "is_archived" not in _ch_cols:
    cursor.execute("ALTER TABLE chat_history ADD COLUMN is_archived INTEGER DEFAULT 0")
if "source_bot" not in _ch_cols:
    cursor.execute("ALTER TABLE chat_history ADD COLUMN source_bot TEXT DEFAULT 'main'")

cursor.execute(
    "CREATE INDEX IF NOT EXISTS idx_chat_history_owner_chat_arch ON chat_history (owner_id, chat_id, is_archived, id)"
)

cursor.execute("""
CREATE TABLE IF NOT EXISTS admin_settings (
    key TEXT PRIMARY KEY,
    value TEXT
)
""")
cursor.execute(
    "INSERT OR IGNORE INTO admin_settings (key, value) VALUES ('live_notify', '0')"
)

cursor.execute("""
CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    owner_id INTEGER,
    source_bot TEXT DEFAULT 'main'
)
""")

cursor.execute("PRAGMA table_info(connections)")
if "source_bot" not in {row[1] for row in cursor.fetchall()}:
    cursor.execute("ALTER TABLE connections ADD COLUMN source_bot TEXT DEFAULT 'main'")

cursor.execute("""
CREATE TABLE IF NOT EXISTS clone_bots (
    token TEXT PRIMARY KEY,
    owner_id INTEGER,
    bot_username TEXT,
    created_at TEXT,
    is_active INTEGER DEFAULT 1
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    expires_at TEXT,
    trial_used INTEGER DEFAULT 0
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS referrals (
    invited_id INTEGER PRIMARY KEY,
    referrer_id INTEGER,
    source_bot TEXT DEFAULT 'main'
)
""")

cursor.execute("PRAGMA table_info(referrals)")
if "source_bot" not in {row[1] for row in cursor.fetchall()}:
    cursor.execute("ALTER TABLE referrals ADD COLUMN source_bot TEXT DEFAULT 'main'")

cursor.execute("""
CREATE TABLE IF NOT EXISTS partner_earnings (
    referrer_id INTEGER PRIMARY KEY,
    earned_stars INTEGER DEFAULT 0,
    paid_buyers_count INTEGER DEFAULT 0
)
""")

cursor.execute("""
INSERT OR IGNORE INTO connections (connection_id, owner_id, source_bot)
SELECT DISTINCT connection_id, owner_id, COALESCE(source_bot, 'main')
FROM chat_history
WHERE connection_id IS NOT NULL AND connection_id != '' AND owner_id IS NOT NULL
""")
conn.commit()


# --- ПРАВА ДОСТУПА, ИСКЛЮЧЕНИЕ ЧАТОВ С АДМИНОМ И ИЗОЛЯЦИЯ КОПИЙ ---
def is_super_admin(user_id: int) -> bool:
    """Главный админ — видит всех из главного бота и всех копий."""
    return int(user_id) in ADMIN_IDS


def is_panel_admin(user_id: int, clone_owner_id: int | None) -> bool:
    """Админ панели: в главном боте — главный админ; в боте-копии — владелец копии (и главный админ)."""
    uid = int(user_id)
    if uid in ADMIN_IDS:
        return True
    if clone_owner_id is not None and uid == int(clone_owner_id):
        return True
    return False


def get_hidden_admin_ids(clone_owner_id: int | None) -> set[int]:
    """ID администраторов, переписка с которыми не должна показываться в списках чатов для админа."""
    hidden = set(ADMIN_IDS)
    if clone_owner_id is not None:
        hidden.add(int(clone_owner_id))
    return hidden


def is_chat_with_admin(message: types.Message, clone_owner_id: int | None) -> bool:
    """Проверяет, относится ли сообщение к переписке пользователя с админом."""
    hidden_ids = get_hidden_admin_ids(clone_owner_id)
    if not hidden_ids:
        return False
    if message.from_user and message.from_user.id in hidden_ids:
        return True
    if message.chat and message.chat.type == "private" and message.chat.id in hidden_ids:
        return True
    return False


def clear_states(bot_key: str, user_id: int):
    waiting_for_broadcast.discard((bot_key, user_id))
    waiting_for_gift.discard((bot_key, user_id))
    waiting_for_price_tariff.pop((bot_key, user_id), None)
    waiting_for_chat_search.pop((bot_key, user_id), None)
    if bot_key == "main":
        waiting_for_clone_token.discard(user_id)


def get_special_invite_link(target_bot_username: str, owner_id: int) -> str:
    uname = target_bot_username or bot_username or "Veylt_bot"
    return f"https://t.me/{uname}?start=ref_{owner_id}"


def _excluded_chat_ids_sql(clone_owner_id: int | None) -> tuple[str, list[int]]:
    hidden = [uid for uid in get_hidden_admin_ids(clone_owner_id) if uid > 0]
    if not hidden:
        return "", []
    placeholders = ",".join("?" for _ in hidden)
    return f" AND chat_id NOT IN ({placeholders})", hidden


def can_view_owner(viewer_id: int, target_owner_id: int, clone_owner_id: int | None, source_bot: str) -> bool:
    if is_super_admin(viewer_id):
        return True

    if clone_owner_id is not None:
        if int(viewer_id) != int(clone_owner_id):
            return False
        cursor.execute(
            """
            SELECT 1 FROM (
                SELECT owner_id AS uid FROM connections WHERE source_bot = ?
                UNION
                SELECT owner_id AS uid FROM chat_history WHERE source_bot = ?
                UNION
                SELECT invited_id AS uid FROM referrals WHERE referrer_id = ? AND source_bot = ?
            ) t WHERE t.uid = ?
            """,
            (source_bot, source_bot, int(viewer_id), source_bot, int(target_owner_id)),
        )
        return cursor.fetchone() is not None

    return False


def get_viewable_owners(
    viewer_id: int,
    clone_owner_id: int | None,
    source_bot: str,
) -> list[tuple[int, str, str, int, int, str]]:
    """Возвращает (owner_id, username, full_name, chats_count, unread_count, bot_source_label)."""
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)

    if is_super_admin(viewer_id) and clone_owner_id is None:
        cursor.execute(f"""
            SELECT
                all_owners.owner_id,
                COALESCE(u.username, ''),
                COALESCE(u.full_name, ''),
                COALESCE((SELECT COUNT(DISTINCT ch.chat_id) FROM chat_history ch WHERE ch.owner_id = all_owners.owner_id{excl_sql}), 0),
                COALESCE((SELECT COUNT(*) FROM chat_history ch2 WHERE ch2.owner_id = all_owners.owner_id AND ch2.is_archived = 0{excl_sql}), 0),
                COALESCE(
                    (SELECT c.source_bot FROM connections c WHERE c.owner_id = all_owners.owner_id ORDER BY c.rowid DESC LIMIT 1),
                    (SELECT ch3.source_bot FROM chat_history ch3 WHERE ch3.owner_id = all_owners.owner_id ORDER BY ch3.id DESC LIMIT 1),
                    'main'
                )
            FROM (
                SELECT DISTINCT owner_id FROM connections WHERE owner_id IS NOT NULL
                UNION
                SELECT DISTINCT owner_id FROM chat_history WHERE owner_id IS NOT NULL
            ) all_owners
            LEFT JOIN users u ON u.user_id = all_owners.owner_id
            ORDER BY 5 DESC, all_owners.owner_id DESC
        """, excl_params + excl_params)
        return cursor.fetchall()

    if clone_owner_id is not None:
        if not is_panel_admin(viewer_id, clone_owner_id):
            return []
        params = [source_bot] + excl_params + [source_bot] + excl_params + [source_bot, source_bot, source_bot]
        cursor.execute(f"""
            SELECT
                clone_owners.owner_id,
                COALESCE(u.username, ''),
                COALESCE(u.full_name, ''),
                COALESCE((SELECT COUNT(DISTINCT ch.chat_id) FROM chat_history ch WHERE ch.owner_id = clone_owners.owner_id AND ch.source_bot = ?{excl_sql}), 0),
                COALESCE((SELECT COUNT(*) FROM chat_history ch2 WHERE ch2.owner_id = clone_owners.owner_id AND ch2.source_bot = ? AND ch2.is_archived = 0{excl_sql}), 0),
                ?
            FROM (
                SELECT DISTINCT owner_id FROM connections WHERE source_bot = ? AND owner_id IS NOT NULL
                UNION
                SELECT DISTINCT owner_id FROM chat_history WHERE source_bot = ? AND owner_id IS NOT NULL
            ) clone_owners
            LEFT JOIN users u ON u.user_id = clone_owners.owner_id
            ORDER BY 5 DESC, clone_owners.owner_id DESC
        """, params)
        return cursor.fetchall()

    return []


def get_invited_count(referrer_id: int, source_bot: str) -> int:
    cursor.execute(
        "SELECT COUNT(*) FROM referrals WHERE referrer_id = ? AND source_bot = ?",
        (referrer_id, source_bot),
    )
    return cursor.fetchone()[0]


def get_all_clone_bots_for_admin() -> list[tuple[str, int, str, int]]:
    cursor.execute(
        "SELECT token, owner_id, COALESCE(bot_username, ''), COALESCE(is_active, 1) FROM clone_bots ORDER BY rowid DESC"
    )
    return cursor.fetchall()


def get_all_active_clone_bots() -> list[tuple[str, int, str]]:
    cursor.execute(
        "SELECT token, owner_id, COALESCE(bot_username, '') FROM clone_bots WHERE is_active = 1 AND owner_id IS NOT NULL"
    )
    return cursor.fetchall()


def get_clone_owner_id_by_token(token: str) -> int | None:
    cursor.execute("SELECT owner_id FROM clone_bots WHERE token = ?", (token,))
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else None


def is_live_notify_enabled(bot_key: str = "main") -> bool:
    setting_key = f"live_notify:{bot_key}"
    cursor.execute("SELECT value FROM admin_settings WHERE key = ?", (setting_key,))
    row = cursor.fetchone()
    return bool(row and row[0] == "1")


def toggle_live_notify(bot_key: str = "main") -> bool:
    setting_key = f"live_notify:{bot_key}"
    new_val = "0" if is_live_notify_enabled(bot_key) else "1"
    cursor.execute(
        """
        INSERT INTO admin_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (setting_key, new_val),
    )
    conn.commit()
    return new_val == "1"


def split_telegram_text(text: str, limit: int = 3900) -> list[str]:
    """Разбивает длинный текст на части, чтобы сообщения не обрезались."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            while len(line) > limit:
                chunks.append(line[:limit])
                line = line[limit:]
            current = line
    if current:
        chunks.append(current)
    return chunks or [text[:limit]]


async def send_long_text_chunks(
    target_bot: Bot,
    chat_id: int,
    chunks: list[str],
    last_reply_markup: InlineKeyboardMarkup | None = None,
):
    for idx, part in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        await target_bot.send_message(
            chat_id,
            part,
            reply_markup=last_reply_markup if is_last else None,
            parse_mode="HTML",
        )


async def show_menu_screen(
    target_bot: Bot,
    call: types.CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    """Показывает текст полностью: короткий — редактированием, длинный — без обрезки частями."""
    msg = call.message
    parts = split_telegram_text(text, limit=3900)

    if len(parts) == 1:
        single_text = parts[0]
        try:
            if msg and msg.photo:
                await msg.edit_caption(
                    caption=single_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            elif msg:
                await msg.edit_text(
                    single_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
            else:
                await target_bot.send_message(
                    call.from_user.id,
                    single_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
        except Exception:
            await target_bot.send_message(
                call.from_user.id,
                single_text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        return

    target_chat_id = msg.chat.id if msg else call.from_user.id
    if msg:
        try:
            await msg.delete()
        except Exception:
            pass
    await send_long_text_chunks(target_bot, target_chat_id, parts, last_reply_markup=reply_markup)


def clean_display_name(raw: str | None) -> str:
    """Убирает [ID: ...] и лишние пробелы из имени или метки."""
    if not raw:
        return ""
    return re.sub(r"\s*\[ID:\s*-?\d+\]", "", raw).strip()


def get_tariffs() -> dict[str, dict]:
    cursor.execute("SELECT tariff_key, price_stars FROM tariff_prices")
    db_prices = {row[0]: int(row[1]) for row in cursor.fetchall() if row[1] and int(row[1]) > 0}
    result: dict[str, dict] = {}
    for key, base in DEFAULT_TARIFFS.items():
        result[key] = {
            "days": base["days"],
            "title": base["title"],
            "price_stars": db_prices.get(key, base["price_stars"]),
        }
    return result


def set_tariff_price(tariff_key: str, price_stars: int) -> bool:
    if tariff_key not in DEFAULT_TARIFFS or price_stars <= 0:
        return False
    cursor.execute(
        """
        INSERT INTO tariff_prices (tariff_key, price_stars)
        VALUES (?, ?)
        ON CONFLICT(tariff_key) DO UPDATE SET price_stars = excluded.price_stars
        """,
        (tariff_key, price_stars),
    )
    conn.commit()
    return True


def register_user(user: types.User | None, source_bot: str = "main"):
    if not user:
        return
    cursor.execute(
        """
        INSERT INTO users (user_id, username, full_name, joined_at, source_bot)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            full_name = excluded.full_name
        """,
        (
            user.id,
            user.username or "",
            user.full_name or "",
            datetime.now().isoformat(),
            source_bot,
        ),
    )
    conn.commit()


def find_user_by_username(raw_username: str, source_bot: str | None = None) -> tuple[int, str, str] | None:
    clean = raw_username.strip().lstrip("@").lower()
    if not clean:
        return None
    if source_bot and source_bot != "main":
        cursor.execute(
            "SELECT user_id, username, full_name FROM users WHERE LOWER(username) = ? AND source_bot = ?",
            (clean, source_bot),
        )
    else:
        cursor.execute(
            "SELECT user_id, username, full_name FROM users WHERE LOWER(username) = ?",
            (clean,),
        )
    return cursor.fetchone()


def get_broadcast_user_ids(source_bot: str) -> list[int]:
    if source_bot == "main":
        cursor.execute("SELECT user_id FROM users")
    else:
        cursor.execute("SELECT user_id FROM users WHERE source_bot = ?", (source_bot,))
    return [row[0] for row in cursor.fetchall()]


def get_owner_chats(
    owner_id: int,
    source_bot: str | None = None,
    clone_owner_id: int | None = None,
) -> list[tuple[int, str, str, int, int]]:
    """Возвращает (chat_id, chat_title, peer_label, unread_count, archived_count) без чатов с админом."""
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
    if source_bot and source_bot != "main":
        params = [owner_id, source_bot] + excl_params
        cursor.execute(f"""
            SELECT
                chat_id,
                MAX(chat_title) AS title,
                MAX(CASE WHEN peer_label != '' THEN peer_label ELSE '' END) AS peer,
                SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END) AS unread_cnt,
                SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END) AS arch_cnt
            FROM chat_history
            WHERE owner_id = ? AND source_bot = ?{excl_sql}
            GROUP BY chat_id
            ORDER BY unread_cnt DESC, MAX(id) DESC
        """, params)
    else:
        params = [owner_id] + excl_params
        cursor.execute(f"""
            SELECT
                chat_id,
                MAX(chat_title) AS title,
                MAX(CASE WHEN peer_label != '' THEN peer_label ELSE '' END) AS peer,
                SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END) AS unread_cnt,
                SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END) AS arch_cnt
            FROM chat_history
            WHERE owner_id = ?{excl_sql}
            GROUP BY chat_id
            ORDER BY unread_cnt DESC, MAX(id) DESC
        """, params)
    return cursor.fetchall()


def get_chat_messages_page(
    owner_id: int,
    chat_id: int,
    is_archived: int,
    page: int,
    per_page: int = 8,
    source_bot: str | None = None,
    clone_owner_id: int | None = None,
) -> tuple[list[tuple], int]:
    """Возвращает сообщения в хронологическом порядке (от ранних к поздним: id ASC)."""
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
    if source_bot and source_bot != "main":
        where_sql = f"owner_id = ? AND chat_id = ? AND is_archived = ? AND source_bot = ?{excl_sql}"
        base_params = [owner_id, chat_id, is_archived, source_bot] + excl_params
    else:
        where_sql = f"owner_id = ? AND chat_id = ? AND is_archived = ?{excl_sql}"
        base_params = [owner_id, chat_id, is_archived] + excl_params

    cursor.execute(f"SELECT COUNT(*) FROM chat_history WHERE {where_sql}", base_params)
    total = cursor.fetchone()[0]
    offset = page * per_page
    cursor.execute(
        f"""
        SELECT id, sender_label, recipient_label, text, media_type, created_at
        FROM chat_history
        WHERE {where_sql}
        ORDER BY id ASC
        LIMIT ? OFFSET ?
        """,
        base_params + [per_page, offset],
    )
    return cursor.fetchall(), total


def archive_chat_messages(
    owner_id: int,
    chat_id: int,
    max_id: int | None = None,
    source_bot: str | None = None,
    clone_owner_id: int | None = None,
) -> int:
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
    if source_bot and source_bot != "main":
        if max_id is not None:
            cursor.execute(
                f"""
                UPDATE chat_history
                SET is_archived = 1
                WHERE owner_id = ? AND chat_id = ? AND source_bot = ? AND is_archived = 0 AND id <= ?{excl_sql}
                """,
                [owner_id, chat_id, source_bot, max_id] + excl_params,
            )
        else:
            cursor.execute(
                f"""
                UPDATE chat_history
                SET is_archived = 1
                WHERE owner_id = ? AND chat_id = ? AND source_bot = ? AND is_archived = 0{excl_sql}
                """,
                [owner_id, chat_id, source_bot] + excl_params,
            )
    else:
        if max_id is not None:
            cursor.execute(
                f"""
                UPDATE chat_history
                SET is_archived = 1
                WHERE owner_id = ? AND chat_id = ? AND is_archived = 0 AND id <= ?{excl_sql}
                """,
                [owner_id, chat_id, max_id] + excl_params,
            )
        else:
            cursor.execute(
                f"""
                UPDATE chat_history
                SET is_archived = 1
                WHERE owner_id = ? AND chat_id = ? AND is_archived = 0{excl_sql}
                """,
                [owner_id, chat_id] + excl_params,
            )
    updated = cursor.rowcount
    conn.commit()
    return updated


def search_chat_messages(
    owner_id: int,
    chat_id: int,
    query_text: str,
    limit: int = 30,
    source_bot: str | None = None,
    clone_owner_id: int | None = None,
) -> list[tuple]:
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
    pattern = f"%{query_text.strip()}%"
    if source_bot and source_bot != "main":
        cursor.execute(f"""
            SELECT sender_label, recipient_label, text, media_type, created_at, is_archived
            FROM chat_history
            WHERE owner_id = ? AND chat_id = ? AND source_bot = ? AND text LIKE ?{excl_sql}
            ORDER BY id ASC
            LIMIT ?
        """, [owner_id, chat_id, source_bot, pattern] + excl_params + [limit])
    else:
        cursor.execute(f"""
            SELECT sender_label, recipient_label, text, media_type, created_at, is_archived
            FROM chat_history
            WHERE owner_id = ? AND chat_id = ? AND text LIKE ?{excl_sql}
            ORDER BY id ASC
            LIMIT ?
        """, [owner_id, chat_id, pattern] + excl_params + [limit])
    return cursor.fetchall()


def export_chat_history_txt(
    owner_id: int,
    chat_id: int,
    source_bot: str | None = None,
    clone_owner_id: int | None = None,
) -> str:
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
    if source_bot and source_bot != "main":
        cursor.execute(f"""
            SELECT sender_label, recipient_label, text, media_type, created_at
            FROM chat_history
            WHERE owner_id = ? AND chat_id = ? AND source_bot = ?{excl_sql}
            ORDER BY id ASC
        """, [owner_id, chat_id, source_bot] + excl_params)
    else:
        cursor.execute(f"""
            SELECT sender_label, recipient_label, text, media_type, created_at
            FROM chat_history
            WHERE owner_id = ? AND chat_id = ?{excl_sql}
            ORDER BY id ASC
        """, [owner_id, chat_id] + excl_params)
    rows = cursor.fetchall()
    if not rows:
        return "История чата пуста."

    lines = []
    for sender_lbl, _, msg_text, m_type, created_at in rows:
        sender_clean = clean_display_name(sender_lbl)
        media_tag = f" [{m_type}]" if m_type else ""
        body = msg_text if msg_text else "[без текста]"
        lines.append(f"{created_at} | {sender_clean}{media_tag}")
        lines.append(body)
        lines.append("-" * 30)
    return "\n".join(lines)


def get_scoped_stats(source_bot: str, clone_owner_id: int | None) -> dict:
    now_iso = datetime.now().isoformat()
    excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)

    if clone_owner_id is None:
        cursor.execute("SELECT COUNT(*) FROM users")
        total_users = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM subscriptions WHERE expires_at > ?", (now_iso,))
        active_subs = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM subscriptions WHERE trial_used = 1")
        trial_users = cursor.fetchone()[0]

        cursor.execute("""
            SELECT COUNT(DISTINCT owner_id) FROM (
                SELECT owner_id FROM connections WHERE owner_id IS NOT NULL
                UNION
                SELECT owner_id FROM chat_history WHERE owner_id IS NOT NULL
            )
        """)
        connected_owners = cursor.fetchone()[0]

        cursor.execute(f"SELECT COUNT(*) FROM chat_history WHERE is_archived = 0{excl_sql}", excl_params)
        unread_chat_msgs = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM referrals")
        total_referrals = cursor.fetchone()[0]

        cursor.execute("SELECT COUNT(*) FROM clone_bots WHERE is_active = 1")
        active_clones = cursor.fetchone()[0]

        cursor.execute("SELECT COALESCE(SUM(earned_stars), 0) FROM partner_earnings")
        total_partner_stars = cursor.fetchone()[0]

        return {
            "total_users": total_users,
            "active_subs": active_subs,
            "trial_users": trial_users,
            "connected_owners": connected_owners,
            "unread_chat_msgs": unread_chat_msgs,
            "total_referrals": total_referrals,
            "active_clones": active_clones,
            "total_partner_stars": total_partner_stars,
        }

    cursor.execute("SELECT COUNT(*) FROM users WHERE source_bot = ?", (source_bot,))
    total_users = cursor.fetchone()[0]

    cursor.execute(
        """
        SELECT COUNT(*) FROM subscriptions s
        JOIN users u ON u.user_id = s.user_id
        WHERE u.source_bot = ? AND s.expires_at > ?
        """,
        (source_bot, now_iso),
    )
    active_subs = cursor.fetchone()[0]

    cursor.execute(
        "SELECT COUNT(*) FROM referrals WHERE referrer_id = ? AND source_bot = ?",
        (clone_owner_id, source_bot),
    )
    total_referrals = cursor.fetchone()[0]

    cursor.execute(
        """
        SELECT COUNT(DISTINCT owner_id) FROM (
            SELECT owner_id FROM connections WHERE source_bot = ? AND owner_id IS NOT NULL
            UNION
            SELECT owner_id FROM chat_history WHERE source_bot = ? AND owner_id IS NOT NULL
        )
        """,
        (source_bot, source_bot),
    )
    connected_owners = cursor.fetchone()[0]

    cursor.execute(
        f"SELECT COUNT(*) FROM chat_history WHERE source_bot = ? AND is_archived = 0{excl_sql}",
        [source_bot] + excl_params,
    )
    unread_chat_msgs = cursor.fetchone()[0]

    return {
        "total_users": total_users,
        "active_subs": active_subs,
        "connected_owners": connected_owners,
        "unread_chat_msgs": unread_chat_msgs,
        "total_referrals": total_referrals,
    }


# --- ПОДПИСКИ И ПАРТНЁРСКАЯ ПРОГРАММА (30% ЗВЁЗД) ---
def get_subscription_info(user_id: int):
    cursor.execute("SELECT expires_at, trial_used FROM subscriptions WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    if not row:
        return None, False
    expires_at = datetime.fromisoformat(row[0]) if row[0] else None
    trial_used = bool(row[1])
    return expires_at, trial_used


def is_subscription_active(user_id: int) -> bool:
    expires_at, _ = get_subscription_info(user_id)
    if not expires_at:
        return False
    return expires_at > datetime.now()


def extend_subscription(user_id: int, days: int, mark_trial: bool = False):
    expires_at, trial_used = get_subscription_info(user_id)
    now = datetime.now()
    base_time = expires_at if (expires_at and expires_at > now) else now
    new_expires = base_time + timedelta(days=days)
    new_trial_used = 1 if (trial_used or mark_trial) else 0

    cursor.execute("""
        INSERT OR REPLACE INTO subscriptions (user_id, expires_at, trial_used)
        VALUES (?, ?, ?)
    """, (user_id, new_expires.isoformat(), new_trial_used))
    conn.commit()
    return new_expires


def register_referral(invited_id: int, referrer_id: int, source_bot: str = "main"):
    if invited_id == referrer_id:
        return
    cursor.execute("SELECT referrer_id FROM referrals WHERE invited_id = ?", (invited_id,))
    if cursor.fetchone():
        return

    cursor.execute(
        "INSERT INTO referrals (invited_id, referrer_id, source_bot) VALUES (?, ?, ?)",
        (invited_id, referrer_id, source_bot),
    )
    cursor.execute("""
        INSERT OR IGNORE INTO partner_earnings (referrer_id, earned_stars, paid_buyers_count)
        VALUES (?, 0, 0)
    """, (referrer_id,))
    conn.commit()


async def process_partner_reward(buyer_id: int, paid_stars: int):
    cursor.execute("SELECT referrer_id FROM referrals WHERE invited_id = ?", (buyer_id,))
    ref_row = cursor.fetchone()
    if not ref_row:
        return

    referrer_id = ref_row[0]
    reward_stars = max(1, (paid_stars * PARTNER_SHARE_PERCENT) // 100) if paid_stars > 0 else 0
    if reward_stars <= 0:
        return

    cursor.execute("""
        INSERT OR IGNORE INTO partner_earnings (referrer_id, earned_stars, paid_buyers_count)
        VALUES (?, 0, 0)
    """, (referrer_id,))
    cursor.execute(
        """
        UPDATE partner_earnings
        SET earned_stars = earned_stars + ?, paid_buyers_count = paid_buyers_count + 1
        WHERE referrer_id = ?
        """,
        (reward_stars, referrer_id),
    )
    conn.commit()

    try:
        await bot.send_message(
            referrer_id,
            f"⭐️ <b>Партнёрское начисление!</b>\n"
            f"Ваш приглашённый пользователь оплатил подписку ({paid_stars} ⭐️).\n"
            f"Вам начислено <b>+{reward_stars} ⭐️</b> (30% от покупки).",
            parse_mode="HTML",
        )
    except Exception as e:
        logging.warning(f"Не удалось отправить уведомление партнёру {referrer_id}: {e}")


# --- КЛАВИАТУРЫ ДЛЯ ГЛАВНОГО БОТА И БОТА-КОПИИ ---
def build_main_menu_kb(user_id: int, clone_owner_id: int | None) -> InlineKeyboardMarkup:
    _, trial_used = get_subscription_info(user_id)
    buttons = []
    if not trial_used:
        buttons.append([
            InlineKeyboardButton(
                text=f"🎁 Пробный доступ ({TRIAL_DAYS} дня бесплатно)",
                callback_data="activate_trial",
            )
        ])

    if clone_owner_id is None:
        buttons.append([InlineKeyboardButton(text="⭐️ Купить подписку (Stars)", callback_data="tariffs")])
        if is_super_admin(user_id):
            buttons.append([InlineKeyboardButton(text="🤖 Подключить бота-копию", callback_data="connect_clone")])
            buttons.append([InlineKeyboardButton(text="👥 Мои приглашённые и чаты", callback_data="ref_owners")])
        buttons.append([InlineKeyboardButton(text="⭐️ Заработать звёзды", callback_data="earn_stars")])

    buttons.extend([
        [InlineKeyboardButton(text="📊 Моя подписка", callback_data="my_sub")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="guide")],
    ])

    if is_panel_admin(user_id, clone_owner_id):
        buttons.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def build_admin_panel_kb(bot_key: str) -> InlineKeyboardMarkup:
    live_status = "ВКЛ 🔔" if is_live_notify_enabled(bot_key) else "ВЫКЛ 🔕"
    rows = [
        [InlineKeyboardButton(text="📈 Полная статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="👥 Подключённые аккаунты", callback_data="admin_owners")],
        [InlineKeyboardButton(text=f"Уведомления о новых: {live_status}", callback_data="admin_toggle_live")],
        [InlineKeyboardButton(text="⭐️ Настроить цены (Stars)", callback_data="admin_prices")],
        [InlineKeyboardButton(text="🎁 Подарить подписку", callback_data="admin_gift")],
        [InlineKeyboardButton(text="📣 Сделать рассылку", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_prices_kb() -> InlineKeyboardMarkup:
    tariffs = get_tariffs()
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{info['title']} — сейчас {info['price_stars']} ⭐️",
                callback_data=f"setprice_{key}",
            )
        ]
        for key, info in tariffs.items()
    ]
    buttons.append([InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")]]
    )


def tariffs_kb() -> InlineKeyboardMarkup:
    tariffs = get_tariffs()
    buttons = [
        [
            InlineKeyboardButton(
                text=f"⭐️ {info['title']} — {info['price_stars']} звёзд",
                callback_data=f"buy_{key}",
            )
        ]
        for key, info in tariffs.items()
    ]
    buttons.append([InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")]]
    )


def delete_back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="delete_msg")]]
    )


def build_start_text(user_id: int, current_bot_username: str, clone_owner_id: int | None) -> str:
    title = html.escape(current_bot_username) if current_bot_username else "Veylt_bot"
    base = (
        f"<b>{title} 👁‍🗨</b>\n"
        "Покажет, что удалили, изменили или скрыли\n\n"
        "<b>Возможности</b>\n"
        "- сохраняет удалённые сообщения\n"
        "- показывает правки (было / стало)\n"
        "- ловит исчезающие фото и видео (одноразовые)\n"
        "- работает 24/7, даже когда вы оффлайн\n\n"
    )
    if clone_owner_id is None:
        ref_link = get_special_invite_link(current_bot_username, user_id)
        base += f"🔗 <b>Ваша спец-ссылка:</b>\n<code>{html.escape(ref_link)}</code>\n\n"

    base += (
        "<b>Ваши данные под защитой</b>\n"
        "Шифрование · Автоудаление · Полный контроль"
    )
    return base


def build_stats_text(source_bot: str, clone_owner_id: int | None, current_bot_username: str) -> str:
    s = get_scoped_stats(source_bot, clone_owner_id)
    if clone_owner_id is None:
        return (
            "📈 <b>Полная статистика бота (включая все копии)</b>\n\n"
            f"👤 Всего пользователей: <b>{s['total_users']}</b>\n"
            f"✅ Активных подписок: <b>{s['active_subs']}</b>\n"
            f"🎁 Использовали триал: <b>{s['trial_users']}</b>\n"
            f"💼 Владельцев с бизнес-подключением: <b>{s['connected_owners']}</b>\n"
            f"🤖 Активных ботов-копий: <b>{s['active_clones']}</b>\n"
            f"🔴 Новых сообщений в чатах: <b>{s['unread_chat_msgs']}</b>\n"
            f"👥 Всего рефералов: <b>{s['total_referrals']}</b>\n"
            f"⭐️ Начислено партнёрских звёзд: <b>{s['total_partner_stars']} ⭐️</b>"
        )

    spec_link = get_special_invite_link(current_bot_username, clone_owner_id)
    return (
        "📈 <b>Статистика вашего бота</b>\n\n"
        f"🔗 <b>Ваша спец-ссылка:</b>\n<code>{html.escape(spec_link)}</code>\n\n"
        f"👤 Пользователей в боте: <b>{s['total_users']}</b>\n"
        f"✅ Активных подписок: <b>{s['active_subs']}</b>\n"
        f"👥 Приглашено по спец-ссылке: <b>{s['total_referrals']}</b>\n"
        f"💼 Подключили бизнес-аккаунт: <b>{s['connected_owners']}</b>\n"
        f"🔴 Новых сообщений в чатах: <b>{s['unread_chat_msgs']}</b>"
    )


# --- РАБОТА С МЕДИА, ОТПРАВИТЕЛЕМ/ПОЛУЧАТЕЛЕМ И АРХИВОМ В ТГ-КАНАЛ ---
def format_user_label(user: types.User | None) -> str:
    if not user:
        return "Неизвестный"
    uname = f" (@{user.username})" if user.username else ""
    return f"{user.full_name}{uname}"


def resolve_sender_and_recipient(message: types.Message, owner_id: int) -> tuple[str, str, str]:
    sender_label = format_user_label(message.from_user)
    is_outgoing = bool(message.from_user and message.from_user.id == owner_id)

    if message.chat.type == "private":
        if is_outgoing:
            peer_title = message.chat.full_name or str(message.chat.id)
            peer_uname = f" (@{message.chat.username})" if message.chat.username else ""
            recipient_label = f"{peer_title}{peer_uname}"
            peer_label = recipient_label
        else:
            cursor.execute("SELECT username, full_name FROM users WHERE user_id = ?", (owner_id,))
            urow = cursor.fetchone()
            if urow:
                ouname = f" (@{urow[0]})" if urow[0] else ""
                recipient_label = f"{urow[1] or 'Владелец'}{ouname}"
            else:
                recipient_label = "Владелец"
            peer_label = sender_label
    else:
        group_title = message.chat.title or str(message.chat.id)
        recipient_label = f"Чат «{group_title}»"
        peer_label = group_title

    return sender_label, recipient_label, peer_label


def get_media_info(msg: types.Message):
    if msg.photo:
        return "photo", msg.photo[-1].file_id
    if msg.video:
        return "video", msg.video.file_id
    if msg.voice:
        return "voice", msg.voice.file_id
    if msg.video_note:
        return "video_note", msg.video_note.file_id
    if msg.animation:
        return "animation", msg.animation.file_id
    if msg.audio:
        return "audio", msg.audio.file_id
    if msg.document:
        return "document", msg.document.file_id
    if msg.sticker:
        return "sticker", msg.sticker.file_id
    return None, None


def is_ephemeral_message(msg: types.Message) -> bool:
    return bool(
        getattr(msg, "has_protected_content", False)
        or getattr(msg, "has_media_spoiler", False)
        or (msg.photo and getattr(msg.photo[-1], "ttl_seconds", None))
        or (msg.video and getattr(msg.video, "ttl_seconds", None))
    )


async def send_media_via_bot(
    target_bot: Bot,
    chat_id: int,
    media_type: str,
    file_id: str,
    caption: str | None = None,
    footer: str | None = None,
):
    full_caption = caption or ""
    if footer:
        full_caption = f"{full_caption}\n\n{footer}".strip() if full_caption else footer

    try:
        buffer = io.BytesIO()
        await target_bot.download(file_id, destination=buffer)
        file_bytes = buffer.getvalue()

        if media_type == "photo":
            input_file = BufferedInputFile(file_bytes, filename="photo.jpg")
            await target_bot.send_photo(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "video":
            input_file = BufferedInputFile(file_bytes, filename="video.mp4")
            await target_bot.send_video(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "voice":
            input_file = BufferedInputFile(file_bytes, filename="voice.ogg")
            await target_bot.send_voice(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "video_note":
            if full_caption:
                await target_bot.send_message(chat_id, full_caption, parse_mode="HTML")
            input_file = BufferedInputFile(file_bytes, filename="note.mp4")
            await target_bot.send_video_note(chat_id, input_file)
        elif media_type == "animation":
            input_file = BufferedInputFile(file_bytes, filename="animation.mp4")
            await target_bot.send_animation(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "audio":
            input_file = BufferedInputFile(file_bytes, filename="audio.mp3")
            await target_bot.send_audio(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "document":
            input_file = BufferedInputFile(file_bytes, filename="file.bin")
            await target_bot.send_document(chat_id, input_file, caption=full_caption or None, parse_mode="HTML")
        elif media_type == "sticker":
            input_file = BufferedInputFile(file_bytes, filename="sticker.webp")
            await target_bot.send_sticker(chat_id, input_file)
            if full_caption:
                await target_bot.send_message(chat_id, full_caption, parse_mode="HTML")
    except Exception as e:
        logging.error(f"Ошибка отправки медиа ({media_type}) в чат {chat_id}: {e}", exc_info=True)
        err_text = f"{full_caption}\n⚠️ <i>Не удалось загрузить медиафайл: {e}</i>".strip()
        try:
            await target_bot.send_message(chat_id, err_text, parse_mode="HTML")
        except Exception as send_err:
            logging.error(f"Не удалось отправить текст ошибки в чат {chat_id}: {send_err}")


async def archive_media_to_channel(
    source_bot: Bot,
    message: types.Message,
    media_type: str,
    file_id: str,
    sender_label: str,
    recipient_label: str,
    source_bot_name: str = "main",
):
    if not ARCHIVE_CHANNEL_ID:
        return

    ephemeral_tag = "\n🔥 <b>Одноразовое / защищённое медиа</b>" if is_ephemeral_message(message) else ""
    via_tag = f" • <i>через @{html.escape(source_bot_name)}</i>" if source_bot_name and source_bot_name != "main" else ""
    chat_title = message.chat.title or message.chat.full_name or ""
    msg_caption = message.caption or ""

    header = f"<b>[{media_type}]</b> {html.escape(chat_title)}{via_tag}{ephemeral_tag}".strip()
    if msg_caption:
        header += f"\n<blockquote>{html.escape(msg_caption)}</blockquote>"

    footer = (
        f"📤 <b>От:</b> {html.escape(clean_display_name(sender_label))}\n"
        f"📥 <b>Кому:</b> {html.escape(clean_display_name(recipient_label))}"
    )

    await send_media_via_bot(
        target_bot=source_bot,
        chat_id=ARCHIVE_CHANNEL_ID,
        media_type=media_type,
        file_id=file_id,
        caption=header,
        footer=footer,
    )


async def notify_live_message(
    active_bot: Bot,
    source_bot: str,
    clone_owner_id: int | None,
    owner_id: int,
    chat_id: int,
    sender_label: str,
    text_content: str,
    media_type: str | None,
    created_at: str,
):
    m_tag = f" [{media_type}]" if media_type else ""
    via_tag = f" (@{source_bot})" if source_bot and source_bot != "main" else ""
    body = html.escape(text_content) if text_content else "<i>[без текста]</i>"
    note = (
        f"🕒 {html.escape(created_at)}{m_tag}{html.escape(via_tag)}\n"
        f"<b>{html.escape(clean_display_name(sender_label))}</b>\n"
        f"{body}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Открыть чат",
                callback_data=f"adm_m_{owner_id}_{chat_id}_0_0",
            )
        ]]
    )
    parts = split_telegram_text(note, limit=3900)

    # Уведомление админу копии
    if clone_owner_id is not None and is_live_notify_enabled(source_bot):
        if can_view_owner(clone_owner_id, owner_id, clone_owner_id, source_bot):
            try:
                await send_long_text_chunks(active_bot, clone_owner_id, parts, last_reply_markup=kb)
            except Exception:
                pass

    # Уведомление главному админу из основного бота и всех копий
    if is_live_notify_enabled("main") and ADMIN_IDS:
        for aid in ADMIN_IDS:
            try:
                await send_long_text_chunks(bot, aid, parts, last_reply_markup=kb)
            except Exception:
                pass


# --- РЕГИСТРАЦИЯ ВСЕХ ХЕНДЛЕРОВ НА DISPATCHER (ДЛЯ ГЛАВНОГО БОТА И ЛЮБОЙ КОПИИ) ---
def register_bot_handlers(
    target_dp: Dispatcher,
    target_bot: Bot,
    source_bot: str,
    clone_owner_id: int | None,
    current_bot_username: str,
):
    is_main_bot = clone_owner_id is None

    @target_dp.business_connection()
    async def on_business_connect(connection: types.BusinessConnection):
        register_user(connection.user, source_bot=source_bot)
        cursor.execute(
            "INSERT OR REPLACE INTO connections (connection_id, owner_id, source_bot) VALUES (?, ?, ?)",
            (connection.id, connection.user.id, source_bot),
        )
        conn.commit()
        if connection.is_enabled:
            if is_subscription_active(connection.user.id):
                txt = "✅ Бизнес-аккаунт подключен. Отслеживание активно!"
            else:
                txt = (
                    "✅ Бизнес-аккаунт подключен.\n"
                    "⚠️ Активируйте пробный период или подписку, чтобы получать уведомления."
                )
            await target_bot.send_message(connection.user.id, txt)

    @target_dp.business_message()
    async def on_business_message(message: types.Message):
        conn_id = message.business_connection_id
        cursor.execute("SELECT owner_id FROM connections WHERE connection_id = ?", (conn_id,))
        row = cursor.fetchone()
        if not row:
            bc = await target_bot.get_business_connection(conn_id)
            owner_id = bc.user.id
            register_user(bc.user, source_bot=source_bot)
            cursor.execute(
                "INSERT OR REPLACE INTO connections (connection_id, owner_id, source_bot) VALUES (?, ?, ?)",
                (conn_id, owner_id, source_bot),
            )
            conn.commit()
        else:
            owner_id = row[0]

        media_type, file_id = get_media_info(message)
        sender_label, recipient_label, peer_label = resolve_sender_and_recipient(message, owner_id)
        chat_title = message.chat.title or message.chat.full_name or ""
        text_content = message.text or message.caption or ""
        created_at_str = datetime.now().strftime("%d.%m.%Y %H:%M")

        if media_type and file_id:
            await archive_media_to_channel(
                source_bot=target_bot,
                message=message,
                media_type=media_type,
                file_id=file_id,
                sender_label=sender_label,
                recipient_label=recipient_label,
                source_bot_name=source_bot,
            )

        # Не сохраняем и не показываем в админке переписку пользователя с самим админом
        if not is_chat_with_admin(message, clone_owner_id):
            cursor.execute("""
                INSERT INTO chat_history (
                    owner_id, connection_id, chat_id, chat_title, peer_label,
                    sender_label, recipient_label, message_id, text, media_type, file_id, created_at, is_archived, source_bot
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """, (
                owner_id,
                conn_id,
                message.chat.id,
                chat_title,
                peer_label,
                sender_label,
                recipient_label,
                message.message_id,
                text_content,
                media_type or "",
                file_id or "",
                created_at_str,
                source_bot,
            ))
            conn.commit()

            await notify_live_message(
                active_bot=target_bot,
                source_bot=source_bot,
                clone_owner_id=clone_owner_id,
                owner_id=owner_id,
                chat_id=message.chat.id,
                sender_label=sender_label,
                text_content=text_content,
                media_type=media_type,
                created_at=created_at_str,
            )

        if not is_subscription_active(owner_id):
            return

        if message.from_user and message.from_user.id == owner_id and message.reply_to_message:
            replied = message.reply_to_message
            r_type, r_file_id = get_media_info(replied)
            if r_file_id and is_ephemeral_message(replied):
                r_sender = clean_display_name(format_user_label(replied.from_user))
                caption = "🔥 <b>Перехвачено одноразовое </b>"
                footer = f"👤 <b>Отправитель:</b> {html.escape(r_sender)}"
                await send_media_via_bot(target_bot, owner_id, r_type, r_file_id, caption=caption, footer=footer)

        if message.from_user and message.from_user.id == owner_id:
            return

        sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
        sender_username = (
            f"@{message.from_user.username}"
            if (message.from_user and message.from_user.username)
            else "без юзернейма"
        )

        cursor.execute("""
            INSERT OR REPLACE INTO messages 
            (connection_id, chat_id, message_id, sender_name, sender_username, text, media_type, file_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (conn_id, message.chat.id, message.message_id, sender_name, sender_username, text_content, media_type, file_id))
        conn.commit()

    @target_dp.edited_business_message()
    async def on_edited_message(message: types.Message):
        conn_id = message.business_connection_id
        cursor.execute("SELECT owner_id FROM connections WHERE connection_id = ?", (conn_id,))
        owner_row = cursor.fetchone()
        if not owner_row:
            return
        owner_id = owner_row[0]
        if (message.from_user and message.from_user.id == owner_id) or not is_subscription_active(owner_id):
            return

        cursor.execute("""
            SELECT sender_name, sender_username, text FROM messages
            WHERE connection_id = ? AND chat_id = ? AND message_id = ?
        """, (conn_id, message.chat.id, message.message_id))
        old_msg = cursor.fetchone()
        new_text = message.text or message.caption or "[медиа без текста]"

        if old_msg:
            sender_name, sender_username, old_text = old_msg
            if old_text == new_text:
                return

            report = (
                f"✏️ <b>Сообщение изменено</b>\n"
                f"👤 <b>От:</b> {sender_name} ({sender_username})\n\n"
                f"<b>Было:</b>\n<blockquote>{old_text}</blockquote>\n"
                f"<b>Стало:</b>\n<blockquote>{new_text}</blockquote>"
            )
            await target_bot.send_message(owner_id, report, parse_mode="HTML")

            cursor.execute("""
                UPDATE messages SET text = ?
                WHERE connection_id = ? AND chat_id = ? AND message_id = ?
            """, (new_text, conn_id, message.chat.id, message.message_id))
            conn.commit()

    @target_dp.deleted_business_messages()
    async def on_deleted_messages(deleted: types.BusinessMessagesDeleted):
        conn_id = deleted.business_connection_id
        cursor.execute("SELECT owner_id FROM connections WHERE connection_id = ?", (conn_id,))
        owner_row = cursor.fetchone()
        if not owner_row:
            return
        owner_id = owner_row[0]
        if not is_subscription_active(owner_id):
            return

        for msg_id in deleted.message_ids:
            cursor.execute("""
                SELECT sender_name, sender_username, text, media_type, file_id FROM messages
                WHERE connection_id = ? AND chat_id = ? AND message_id = ?
            """, (conn_id, deleted.chat.id, msg_id))
            saved_msg = cursor.fetchone()

            if saved_msg:
                sender_name, sender_username, text, media_type, file_id = saved_msg
                header = (
                    f"🗑 <b>Сообщение удалено</b>\n"
                    f"👤 <b>От:</b> {sender_name} ({sender_username})\n"
                )
                if text:
                    header += f"\n<b>Текст:</b>\n<blockquote>{text}</blockquote>"

                if file_id and media_type:
                    await send_media_via_bot(target_bot, owner_id, media_type, file_id, caption=header)
                else:
                    await target_bot.send_message(owner_id, header, parse_mode="HTML")

                cursor.execute("""
                    DELETE FROM messages WHERE connection_id = ? AND chat_id = ? AND message_id = ?
                """, (conn_id, deleted.chat.id, msg_id))
                conn.commit()

    # --- ПОДКЛЮЧЕНИЕ КОПИИ И СМЕНА ВЛАДЕЛЬЦА (ТОЛЬКО ДЛЯ ГЛАВНОГО АДМИНА В ГЛАВНОМ БОТЕ) ---
    if is_main_bot:
        @target_dp.callback_query(F.data == "connect_clone")
        async def cb_connect_clone(call: types.CallbackQuery):
            user_id = call.from_user.id
            if not is_super_admin(user_id):
                await call.answer("Недостаточно прав.", show_alert=True)
                return
            clear_states(source_bot, user_id)
            waiting_for_clone_token.add(user_id)

            all_clones = get_all_clone_bots_for_admin()
            clones_lines = []
            for _, c_owner_id, c_uname, is_act in all_clones:
                status = "активен" if is_act else "выключен"
                tag = f"@{c_uname}" if c_uname else "бот"
                spec = get_special_invite_link(c_uname, c_owner_id) if c_uname else ""
                clones_lines.append(
                    f"• {html.escape(tag)} ({status}) — владелец ID: <code>{c_owner_id}</code>\n"
                    f"  <code>{html.escape(spec)}</code>"
                )

            clones_block = "\n\n<b>Подключённые боты-копии:</b>\n" + "\n".join(clones_lines) if clones_lines else ""
            text = (
                "🤖 <b>Подключение бота-копии</b>\n\n"
                "Отправьте новым сообщением токен бота от @BotFather.\n"
                "Если подключаете бота для другого пользователя, укажите его Telegram ID через пробел:\n"
                "<code>TOKEN 123456789</code>\n\n"
                "Сменить владельца уже подключённой копии можно командой:\n"
                "<code>/set_clone_owner @юзернейм_или_ID @бот_копии</code>"
                f"{clones_block}"
            )
            await show_menu_screen(target_bot, call, text, reply_markup=back_kb())
            await call.answer()

        @target_dp.message(Command("set_clone_owner"))
        async def cmd_set_clone_owner(message: types.Message, command: CommandObject):
            if not is_super_admin(message.from_user.id):
                return
            args = (command.args or "").strip().split()
            if len(args) != 2:
                await message.answer(
                    "⚠️ Формат команды:\n"
                    "<code>/set_clone_owner @username_или_ID @bot_username</code>",
                    parse_mode="HTML",
                )
                return

            raw_owner, raw_bot_uname = args
            clean_bot_uname = raw_bot_uname.strip().lstrip("@").lower()

            if raw_owner.isdigit():
                new_owner_id = int(raw_owner)
                owner_label = f"ID <code>{new_owner_id}</code>"
            else:
                found_user = find_user_by_username(raw_owner)
                if not found_user:
                    await message.answer(
                        f"⚠️ Пользователь <code>{html.escape(raw_owner)}</code> не найден в базе. "
                        "Укажите его числовой Telegram ID или попросите нажать /start в боте.",
                        parse_mode="HTML",
                    )
                    return
                new_owner_id, uname, fname = found_user
                owner_label = f"@{uname}" if uname else (fname or f"ID {new_owner_id}")

            cursor.execute(
                "SELECT token, bot_username FROM clone_bots WHERE LOWER(bot_username) = ?",
                (clean_bot_uname,),
            )
            clone_row = cursor.fetchone()
            if not clone_row:
                await message.answer(
                    f"⚠️ Бот-копия <code>@{html.escape(clean_bot_uname)}</code> не найден в базе.",
                    parse_mode="HTML",
                )
                return

            c_token, real_bot_uname = clone_row
            cursor.execute(
                "UPDATE clone_bots SET owner_id = ? WHERE token = ?",
                (new_owner_id, c_token),
            )
            conn.commit()

            # Перезапускаем задачу копии, чтобы подтянулся новый clone_owner_id
            old_task = running_clone_tasks.pop(c_token, None)
            if old_task and not old_task.done():
                old_task.cancel()
            start_clone_bot_task(c_token, new_owner_id, real_bot_uname or clean_bot_uname)

            spec_link = get_special_invite_link(real_bot_uname or clean_bot_uname, new_owner_id)
            await message.answer(
                f"✅ Владелец бота-копии <b>@{html.escape(real_bot_uname or clean_bot_uname)}</b> обновлён!\n"
                f"👤 Новый владелец: <b>{owner_label}</b>\n"
                f"🔗 Спец-ссылка копии:\n<code>{html.escape(spec_link)}</code>\n\n"
                "Попросите нового владельца нажать <code>/start</code> или <code>/admin</code> в своём боте.",
                parse_mode="HTML",
            )

        @target_dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_clone_token)
        async def handle_clone_token_input(message: types.Message):
            user_id = message.from_user.id
            if not is_super_admin(user_id):
                waiting_for_clone_token.discard(user_id)
                return

            parts = (message.text or "").strip().split()
            if not parts:
                await message.answer("⚠️ Отправьте токен от @BotFather:", reply_markup=back_kb())
                return

            raw_token = parts[0]
            target_owner_id = user_id
            if len(parts) >= 2:
                if parts[1].isdigit():
                    target_owner_id = int(parts[1])
                else:
                    found_owner = find_user_by_username(parts[1])
                    if not found_owner:
                        await message.answer(
                            f"⚠️ Пользователь <code>{html.escape(parts[1])}</code> не найден в базе. "
                            "Укажите его числовой ID: <code>TOKEN 123456789</code>",
                            reply_markup=back_kb(),
                            parse_mode="HTML",
                        )
                        return
                    target_owner_id = found_owner[0]

            if not re.match(r"^\d+:[A-Za-z0-9_-]{20,}$", raw_token):
                await message.answer(
                    "⚠️ Некорректный формат токена. Отправьте токен от @BotFather (или <code>TOKEN 123456789</code>):",
                    reply_markup=back_kb(),
                    parse_mode="HTML",
                )
                return

            test_bot = Bot(token=raw_token)
            try:
                me = await test_bot.get_me()
            except Exception:
                await message.answer(
                    "⚠️ Не удалось проверить токен. Убедитесь, что токен верный и бот не заблокирован.",
                    reply_markup=back_kb(),
                )
                return
            finally:
                try:
                    await test_bot.session.close()
                except Exception:
                    pass

            waiting_for_clone_token.discard(user_id)
            c_uname = me.username or ""

            cursor.execute("""
                INSERT INTO clone_bots (token, owner_id, bot_username, created_at, is_active)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(token) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    bot_username = excluded.bot_username,
                    is_active = 1
            """, (raw_token, target_owner_id, c_uname, datetime.now().isoformat()))
            conn.commit()

            # Если копия уже была запущена со старым владельцем — перезапускаем
            old_task = running_clone_tasks.pop(raw_token, None)
            if old_task and not old_task.done():
                old_task.cancel()
            start_clone_bot_task(raw_token, target_owner_id, c_uname)

            tag = f"@{c_uname}" if c_uname else "Бот"
            spec_link = get_special_invite_link(c_uname, target_owner_id)
            await message.answer(
                f"✅ <b>{html.escape(tag)}</b> подключён и запущен!\n"
                f"👤 Владелец копии (ID): <code>{target_owner_id}</code>\n\n"
                f"🔗 <b>Спец-ссылка для приглашения в копию:</b>\n"
                f"<code>{html.escape(spec_link)}</code>\n\n"
                "Владелец копии может открыть своего бота и нажать <code>/start</code> или <code>/admin</code> — "
                "ему доступна личная админ-панель.",
                reply_markup=build_main_menu_kb(user_id, clone_owner_id),
                parse_mode="HTML",
            )

    # --- АДМИН-ПАНЕЛЬ ---
    @target_dp.message(Command("admin"))
    async def cmd_admin(message: types.Message):
        register_user(message.from_user, source_bot=source_bot)
        if not is_panel_admin(message.from_user.id, clone_owner_id):
            return
        clear_states(source_bot, message.from_user.id)
        await message.answer(
            "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
            reply_markup=build_admin_panel_kb(source_bot),
            parse_mode="HTML",
        )

    @target_dp.callback_query(F.data == "admin_panel")
    async def cb_admin_panel(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        clear_states(source_bot, call.from_user.id)
        await show_menu_screen(
            target_bot,
            call,
            "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
            reply_markup=build_admin_panel_kb(source_bot),
        )
        await call.answer()

    @target_dp.callback_query(F.data == "admin_toggle_live")
    async def cb_admin_toggle_live(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        enabled = toggle_live_notify(source_bot)
        await show_menu_screen(
            target_bot,
            call,
            "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
            reply_markup=build_admin_panel_kb(source_bot),
        )
        await call.answer(f"Уведомления о новых: {'ВКЛ' if enabled else 'ВЫКЛ'}")

    @target_dp.callback_query(F.data == "admin_stats")
    async def cb_admin_stats(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        await show_menu_screen(
            target_bot,
            call,
            build_stats_text(source_bot, clone_owner_id, current_bot_username),
            reply_markup=admin_back_kb(),
        )
        await call.answer()

    async def _render_owners_list(call: types.CallbackQuery, admin_mode: bool):
        viewer_id = call.from_user.id
        clear_states(source_bot, viewer_id)
        owners = get_viewable_owners(viewer_id, clone_owner_id, source_bot)

        if admin_mode:
            back_btn = InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")
            if clone_owner_id is not None:
                spec_link = get_special_invite_link(current_bot_username, clone_owner_id)
                header = (
                    "👥 <b>Подключённые аккаунты (ваш бот-копия)</b>\n"
                    f"🔗 <code>{html.escape(spec_link)}</code>\n"
                )
            else:
                header = "👥 <b>Подключённые аккаунты (главный бот + все копии)</b>\n"
            empty_text = header + "\nПока ни один пользователь не подключил бизнес-аккаунт."
        else:
            invited_cnt = get_invited_count(viewer_id, source_bot)
            ref_link = get_special_invite_link(current_bot_username, viewer_id)
            header = (
                "👥 <b>Мои приглашённые и чаты</b>\n"
                f"Ваша личная ссылка: <code>{html.escape(ref_link)}</code>\n"
                f"Приглашено пользователей: <b>{invited_cnt}</b>\n"
            )
            empty_text = header + "\nПока никто из приглашённых не подключил бизнес-аккаунт."
            back_btn = InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")

        if not owners:
            await show_menu_screen(
                target_bot,
                call,
                empty_text,
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[back_btn]]),
            )
            await call.answer()
            return

        lines = [header]
        kb_rows: list[list[InlineKeyboardButton]] = []
        for owner_id, uname, fname, _, unread_cnt, src_bot in owners:
            label = clean_display_name(fname) or (f"@{uname}" if uname else "Пользователь")
            if uname and uname.lower() not in label.lower():
                label = f"{label} (@{uname})"
            badge = f" ({unread_cnt} новых)" if unread_cnt > 0 else ""
            via_note = f" [через @{src_bot}]" if (is_super_admin(viewer_id) and clone_owner_id is None and src_bot and src_bot != "main") else ""
            lines.append(f"• {html.escape(label)}{html.escape(via_note)}{badge}")
            kb_rows.append([
                InlineKeyboardButton(
                    text=f"{label[:24]}{badge}",
                    callback_data=f"adm_u_{owner_id}_{1 if admin_mode else 0}",
                )
            ])
        kb_rows.append([back_btn])

        await show_menu_screen(
            target_bot,
            call,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )
        await call.answer()

    @target_dp.callback_query(F.data == "admin_owners")
    async def cb_admin_owners(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        await _render_owners_list(call, admin_mode=True)

    @target_dp.callback_query(F.data == "ref_owners")
    async def cb_ref_owners(call: types.CallbackQuery):
        if not is_super_admin(call.from_user.id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        await _render_owners_list(call, admin_mode=False)

    @target_dp.callback_query(F.data.startswith("adm_u_"))
    async def cb_owner_chats(call: types.CallbackQuery):
        clear_states(source_bot, call.from_user.id)
        parts = call.data.replace("adm_u_", "", 1).split("_")
        if not parts[0].isdigit():
            await call.answer("Некорректные данные.", show_alert=True)
            return
        owner_id = int(parts[0])
        admin_mode = len(parts) > 1 and parts[1] == "1"

        if not can_view_owner(call.from_user.id, owner_id, clone_owner_id, source_bot):
            await call.answer("Нет доступа к этому аккаунту.", show_alert=True)
            return

        chats = get_owner_chats(
            owner_id,
            source_bot=source_bot if clone_owner_id is not None else None,
            clone_owner_id=clone_owner_id,
        )
        lines = ["💬 <b>Чаты</b>\n"]
        kb_rows: list[list[InlineKeyboardButton]] = []

        if not chats:
            lines.append("Сообщений пока нет.")
        else:
            for chat_id, chat_title, peer_label, unread_cnt, arch_cnt in chats:
                display = clean_display_name(peer_label or chat_title) or "Чат"
                lines.append(f"• <b>{html.escape(display)}</b> — новых: {unread_cnt}, архив: {arch_cnt}")
                btn_badge = f" ({unread_cnt})" if unread_cnt > 0 else ""
                kb_rows.append([
                    InlineKeyboardButton(
                        text=f"💬 {display[:26]}{btn_badge}",
                        callback_data=f"adm_m_{owner_id}_{chat_id}_0_0",
                    )
                ])

        back_target = "admin_owners" if admin_mode else "ref_owners"
        kb_rows.append([InlineKeyboardButton(text="◀️ К списку аккаунтов", callback_data=back_target)])
        await show_menu_screen(
            target_bot,
            call,
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        )
        await call.answer()

    @target_dp.callback_query(F.data.startswith("adm_m_"))
    async def cb_chat_messages(call: types.CallbackQuery):
        clear_states(source_bot, call.from_user.id)
        parts = call.data.replace("adm_m_", "", 1).split("_")
        if len(parts) != 4:
            await call.answer("Некорректные параметры.", show_alert=True)
            return

        try:
            owner_id = int(parts[0])
            chat_id = int(parts[1])
            is_archived = 1 if int(parts[2]) == 1 else 0
            page = max(0, int(parts[3]))
        except ValueError:
            await call.answer("Некорректные числа.", show_alert=True)
            return

        if not can_view_owner(call.from_user.id, owner_id, clone_owner_id, source_bot):
            await call.answer("Нет доступа к этому чату.", show_alert=True)
            return

        if chat_id in get_hidden_admin_ids(clone_owner_id):
            await call.answer("Чат с администратором скрыт.", show_alert=True)
            return

        scoped_bot = source_bot if clone_owner_id is not None else None
        excl_sql, excl_params = _excluded_chat_ids_sql(clone_owner_id)
        per_page = 8
        rows, total = get_chat_messages_page(
            owner_id,
            chat_id,
            is_archived=is_archived,
            page=page,
            per_page=per_page,
            source_bot=scoped_bot,
            clone_owner_id=clone_owner_id,
        )
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
            rows, total = get_chat_messages_page(
                owner_id,
                chat_id,
                is_archived=is_archived,
                page=page,
                per_page=per_page,
                source_bot=scoped_bot,
                clone_owner_id=clone_owner_id,
            )

        if scoped_bot:
            cursor.execute(
                f"SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND source_bot = ? AND is_archived = 0{excl_sql}",
                [owner_id, chat_id, scoped_bot] + excl_params,
            )
            unread_total = cursor.fetchone()[0]
            cursor.execute(
                f"SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND source_bot = ? AND is_archived = 1{excl_sql}",
                [owner_id, chat_id, scoped_bot] + excl_params,
            )
            archived_total = cursor.fetchone()[0]
        else:
            cursor.execute(
                f"SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND is_archived = 0{excl_sql}",
                [owner_id, chat_id] + excl_params,
            )
            unread_total = cursor.fetchone()[0]
            cursor.execute(
                f"SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND is_archived = 1{excl_sql}",
                [owner_id, chat_id] + excl_params,
            )
            archived_total = cursor.fetchone()[0]

        section_title = "📁 Архив" if is_archived == 1 else "🔴 Новые сообщения"
        lines = [f"<b>{section_title}</b>\n"]
        media_items_to_send: list[tuple[str, str, str, str]] = []

        max_shown_id: int | None = None
        if not rows:
            if is_archived == 0:
                lines.append("Новых сообщений нет. Прочитанные находятся в разделе «Архив».")
            else:
                lines.append("Архив пока пуст.")
        else:
            for row_id, sender_lbl, _, msg_text, m_type, created_at in rows:
                max_shown_id = row_id
                sender_clean = clean_display_name(sender_lbl)
                media_note = f" [{m_type}]" if m_type else ""
                body = html.escape(msg_text) if msg_text else "<i>[без текста]</i>"
                lines.append(
                    f"🕒 {html.escape(created_at)} | <b>{html.escape(sender_clean)}</b>{media_note}\n"
                    f"{body}\n"
                )

                if m_type:
                    if scoped_bot:
                        cursor.execute(
                            "SELECT file_id FROM chat_history WHERE id = ? AND source_bot = ?",
                            (row_id, scoped_bot),
                        )
                    else:
                        cursor.execute(
                            "SELECT file_id FROM chat_history WHERE id = ?",
                            (row_id,),
                        )
                    frow = cursor.fetchone()
                    saved_file_id = (frow[0] or "").strip() if frow else ""
                    if saved_file_id:
                        media_items_to_send.append((m_type, saved_file_id, sender_clean, created_at))

        full_text = "\n".join(lines)
        kb_rows: list[list[InlineKeyboardButton]] = []

        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Раньше",
                    callback_data=f"adm_m_{owner_id}_{chat_id}_{is_archived}_{page - 1}",
                )
            )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(
                    text="Дальше ➡️",
                    callback_data=f"adm_m_{owner_id}_{chat_id}_{is_archived}_{page + 1}",
                )
            )
        if nav_row:
            kb_rows.append(nav_row)

        if is_archived == 0 and unread_total > 0:
            arch_row: list[InlineKeyboardButton] = []
            if max_shown_id is not None:
                arch_row.append(
                    InlineKeyboardButton(
                        text="✅ В архив (прочитано)",
                        callback_data=f"adm_ar_{owner_id}_{chat_id}_{max_shown_id}",
                    )
                )
            arch_row.append(
                InlineKeyboardButton(
                    text="📥 Все новые в архив",
                    callback_data=f"adm_ar_{owner_id}_{chat_id}_0",
                )
            )
            kb_rows.append(arch_row)

        if is_archived == 0:
            kb_rows.append([
                InlineKeyboardButton(
                    text=f"📁 Архив ({archived_total})",
                    callback_data=f"adm_m_{owner_id}_{chat_id}_1_0",
                )
            ])
        else:
            kb_rows.append([
                InlineKeyboardButton(
                    text=f"🔴 Новые ({unread_total})",
                    callback_data=f"adm_m_{owner_id}_{chat_id}_0_0",
                )
            ])

        kb_rows.append([
            InlineKeyboardButton(text="🔍 Поиск", callback_data=f"adm_sr_{owner_id}_{chat_id}"),
            InlineKeyboardButton(text="📄 Экспорт .txt", callback_data=f"adm_ex_{owner_id}_{chat_id}"),
        ])
        kb_rows.append([InlineKeyboardButton(text="◀️ К чатам", callback_data=f"adm_u_{owner_id}_{1 if is_panel_admin(call.from_user.id, clone_owner_id) else 0}")])

        await show_menu_screen(target_bot, call, full_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))

        for m_type, f_id, s_clean, c_at in media_items_to_send:
            m_caption = f"🕒 {html.escape(c_at)} | <b>{html.escape(s_clean)}</b> [{html.escape(m_type)}]"
            await send_media_via_bot(
                target_bot=target_bot,
                chat_id=call.from_user.id,
                media_type=m_type,
                file_id=f_id,
                caption=m_caption,
            )

        await call.answer()

    @target_dp.callback_query(F.data.startswith("adm_ar_"))
    async def cb_archive_messages(call: types.CallbackQuery):
        parts = call.data.replace("adm_ar_", "", 1).split("_")
        if len(parts) != 3:
            await call.answer("Некорректные параметры.", show_alert=True)
            return

        try:
            owner_id = int(parts[0])
            chat_id = int(parts[1])
            max_id_val = int(parts[2])
        except ValueError:
            await call.answer("Некорректные числа.", show_alert=True)
            return

        if not can_view_owner(call.from_user.id, owner_id, clone_owner_id, source_bot):
            await call.answer("Нет доступа.", show_alert=True)
            return

        scoped_bot = source_bot if clone_owner_id is not None else None
        moved = archive_chat_messages(
            owner_id,
            chat_id,
            max_id=max_id_val if max_id_val > 0 else None,
            source_bot=scoped_bot,
            clone_owner_id=clone_owner_id,
        )
        await call.answer(f"В архив: {moved}")

        call.data = f"adm_m_{owner_id}_{chat_id}_0_0"
        await cb_chat_messages(call)

    @target_dp.callback_query(F.data.startswith("adm_sr_"))
    async def cb_chat_search_prompt(call: types.CallbackQuery):
        parts = call.data.replace("adm_sr_", "", 1).split("_")
        if len(parts) != 2:
            await call.answer("Некорректные параметры.", show_alert=True)
            return

        try:
            owner_id = int(parts[0])
            chat_id = int(parts[1])
        except ValueError:
            await call.answer("Некорректные числа.", show_alert=True)
            return

        if not can_view_owner(call.from_user.id, owner_id, clone_owner_id, source_bot):
            await call.answer("Нет доступа.", show_alert=True)
            return

        clear_states(source_bot, call.from_user.id)
        waiting_for_chat_search[(source_bot, call.from_user.id)] = (owner_id, chat_id)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад в чат", callback_data=f"adm_m_{owner_id}_{chat_id}_0_0")
            ]]
        )
        await show_menu_screen(
            target_bot,
            call,
            "🔍 <b>Поиск по переписке</b>\n\nОтправьте слово или фразу:",
            reply_markup=kb,
        )
        await call.answer()

    @target_dp.message(lambda msg: msg.from_user and (source_bot, msg.from_user.id) in waiting_for_chat_search)
    async def handle_chat_search(message: types.Message):
        viewer_id = message.from_user.id
        owner_id, chat_id = waiting_for_chat_search.pop((source_bot, viewer_id))

        if not can_view_owner(viewer_id, owner_id, clone_owner_id, source_bot):
            await message.answer("Нет доступа к этому чату.")
            return

        query_text = (message.text or "").strip()
        if not query_text:
            await message.answer("⚠️ Введите текст для поиска.")
            return

        scoped_bot = source_bot if clone_owner_id is not None else None
        matches = search_chat_messages(
            owner_id,
            chat_id,
            query_text,
            limit=30,
            source_bot=scoped_bot,
            clone_owner_id=clone_owner_id,
        )
        lines = [f"🔍 <b>Поиск:</b> {html.escape(query_text)}\n"]
        if not matches:
            lines.append("Совпадений не найдено.")
        else:
            for sender_lbl, _, msg_text, m_type, created_at, is_arch in matches:
                sender_clean = clean_display_name(sender_lbl)
                place = "архив" if is_arch else "новое"
                media_note = f" [{m_type}]" if m_type else ""
                lines.append(
                    f"🕒 {html.escape(created_at)} | <b>{html.escape(sender_clean)}</b> ({place}){media_note}\n"
                    f"{html.escape(msg_text)}\n"
                )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Вернуться в чат", callback_data=f"adm_m_{owner_id}_{chat_id}_0_0")
            ]]
        )
        await send_long_text_chunks(target_bot, message.chat.id, split_telegram_text("\n".join(lines), limit=3900), last_reply_markup=kb)

    @target_dp.callback_query(F.data.startswith("adm_ex_"))
    async def cb_export_chat(call: types.CallbackQuery):
        parts = call.data.replace("adm_ex_", "", 1).split("_")
        if len(parts) != 2:
            await call.answer("Некорректные параметры.", show_alert=True)
            return

        try:
            owner_id = int(parts[0])
            chat_id = int(parts[1])
        except ValueError:
            await call.answer("Некорректные числа.", show_alert=True)
            return

        if not can_view_owner(call.from_user.id, owner_id, clone_owner_id, source_bot):
            await call.answer("Нет доступа.", show_alert=True)
            return

        scoped_bot = source_bot if clone_owner_id is not None else None
        txt_data = export_chat_history_txt(
            owner_id,
            chat_id,
            source_bot=scoped_bot,
            clone_owner_id=clone_owner_id,
        ).encode("utf-8")
        doc = BufferedInputFile(txt_data, filename="chat_history.txt")
        await target_bot.send_document(
            call.from_user.id,
            doc,
            caption="📄 История переписки",
        )
        await call.answer("Файл отправлен")

    @target_dp.callback_query(F.data == "admin_prices")
    async def cb_admin_prices(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        waiting_for_price_tariff.pop((source_bot, call.from_user.id), None)
        await show_menu_screen(
            target_bot,
            call,
            "⭐️ <b>Настройка цен тарифов (в звёздах Telegram)</b>\n\n"
            "Выберите тариф, цену которого хотите изменить:",
            reply_markup=admin_prices_kb(),
        )
        await call.answer()

    @target_dp.callback_query(F.data.startswith("setprice_"))
    async def cb_select_price_tariff(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        tariff_key = call.data.replace("setprice_", "", 1)
        tariffs = get_tariffs()
        tariff = tariffs.get(tariff_key)
        if not tariff:
            await call.answer("Тариф не найден.", show_alert=True)
            return

        clear_states(source_bot, call.from_user.id)
        waiting_for_price_tariff[(source_bot, call.from_user.id)] = tariff_key
        await show_menu_screen(
            target_bot,
            call,
            f"⭐️ <b>Новая цена для тарифа «{tariff['title']}»</b>\n"
            f"Текущая цена: <b>{tariff['price_stars']} ⭐️</b>\n\n"
            "Отправьте новым сообщением целое число звёзд (например: <code>100</code>):",
            reply_markup=admin_back_kb(),
        )
        await call.answer()

    @target_dp.message(lambda msg: msg.from_user and (source_bot, msg.from_user.id) in waiting_for_price_tariff)
    async def handle_new_tariff_price(message: types.Message):
        admin_id = message.from_user.id
        if not is_panel_admin(admin_id, clone_owner_id):
            waiting_for_price_tariff.pop((source_bot, admin_id), None)
            return

        tariff_key = waiting_for_price_tariff.get((source_bot, admin_id), "")
        raw_val = (message.text or "").strip()
        if not raw_val.isdigit() or int(raw_val) <= 0:
            await message.answer(
                "⚠️ Введите положительное целое число звёзд (например: <code>75</code>):",
                parse_mode="HTML",
            )
            return

        new_price = int(raw_val)
        if not set_tariff_price(tariff_key, new_price):
            waiting_for_price_tariff.pop((source_bot, admin_id), None)
            await message.answer("⚠️ Не удалось обновить цену тарифа.")
            return

        waiting_for_price_tariff.pop((source_bot, admin_id), None)
        tariff = get_tariffs()[tariff_key]
        await message.answer(
            f"✅ Цена для тарифа <b>{tariff['title']}</b> обновлена: <b>{new_price} ⭐️</b>.",
            reply_markup=admin_prices_kb(),
            parse_mode="HTML",
        )

    @target_dp.callback_query(F.data == "admin_gift")
    async def cb_admin_gift(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        clear_states(source_bot, call.from_user.id)
        waiting_for_gift.add((source_bot, call.from_user.id))
        await show_menu_screen(
            target_bot,
            call,
            "🎁 <b>Подарить подписку по нику</b>\n\n"
            "Отправьте следующим сообщением ник пользователя и количество дней через пробел:\n"
            "<code>@username 30</code>\n\n"
            "Важно: пользователь должен хотя бы раз зайти в бота, чтобы его ник был в базе.",
            reply_markup=admin_back_kb(),
        )
        await call.answer()

    @target_dp.message(lambda msg: msg.from_user and (source_bot, msg.from_user.id) in waiting_for_gift)
    async def handle_gift_subscription(message: types.Message):
        admin_id = message.from_user.id
        if not is_panel_admin(admin_id, clone_owner_id):
            waiting_for_gift.discard((source_bot, admin_id))
            return

        parts = (message.text or "").strip().split()
        if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) <= 0:
            await message.answer(
                "⚠️ Формат неверный. Отправьте ник и количество дней через пробел, например:\n"
                "<code>@username 14</code>",
                parse_mode="HTML",
            )
            return

        raw_nick, days_str = parts
        days = int(days_str)
        target = find_user_by_username(raw_nick, source_bot=source_bot if clone_owner_id is not None else None)
        if not target:
            await message.answer(
                f"⚠️ Пользователь <code>{raw_nick}</code> не найден в базе этого бота.",
                parse_mode="HTML",
            )
            return

        waiting_for_gift.discard((source_bot, admin_id))
        target_user_id, target_username, target_name = target
        new_expires = extend_subscription(target_user_id, days)

        nick_label = f"@{target_username}" if target_username else (target_name or "Пользователь")
        await message.answer(
            f"🎁 Подписка подарена пользователю <b>{nick_label}</b> на <b>{days} дн.</b>\n"
            f"⏳ Новая дата окончания: <b>{new_expires.strftime('%d.%m.%Y %H:%M')}</b>",
            reply_markup=build_admin_panel_kb(source_bot),
            parse_mode="HTML",
        )

        try:
            await target_bot.send_message(
                target_user_id,
                f"🎁 <b>Вам подарена подписка на {days} дн.!</b>\n"
                f"⏳ Подписка активна до: <b>{new_expires.strftime('%d.%m.%Y %H:%M')}</b>",
                reply_markup=build_main_menu_kb(target_user_id, clone_owner_id),
                parse_mode="HTML",
            )
        except Exception as e:
            logging.warning(f"Не удалось уведомить пользователя {target_user_id} о подарке: {e}")

    @target_dp.callback_query(F.data == "admin_broadcast")
    async def cb_admin_broadcast(call: types.CallbackQuery):
        if not is_panel_admin(call.from_user.id, clone_owner_id):
            await call.answer("Недостаточно прав.", show_alert=True)
            return
        clear_states(source_bot, call.from_user.id)
        waiting_for_broadcast.add((source_bot, call.from_user.id))
        await show_menu_screen(
            target_bot,
            call,
            "📣 <b>Рассылка пользователям</b>\n\n"
            "Отправьте следующим сообщением текст (или пост), который нужно разослать пользователям этого бота.",
            reply_markup=admin_back_kb(),
        )
        await call.answer()

    @target_dp.message(lambda msg: msg.from_user and (source_bot, msg.from_user.id) in waiting_for_broadcast)
    async def handle_broadcast_message(message: types.Message):
        admin_id = message.from_user.id
        if not is_panel_admin(admin_id, clone_owner_id):
            waiting_for_broadcast.discard((source_bot, admin_id))
            return

        waiting_for_broadcast.discard((source_bot, admin_id))
        user_ids = get_broadcast_user_ids(source_bot)
        status_msg = await message.answer(
            f"⏳ Начинаю рассылку по <b>{len(user_ids)}</b> пользователям...",
            parse_mode="HTML",
        )

        sent_count = 0
        failed_count = 0

        for uid in user_ids:
            try:
                await target_bot.copy_message(
                    chat_id=uid,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
                sent_count += 1
            except Exception:
                failed_count += 1
            await asyncio.sleep(0.05)

        await status_msg.edit_text(
            f"✅ <b>Рассылка завершена!</b>\n\n"
            f"• Доставлено: <b>{sent_count}</b>\n"
            f"• Не доставлено (блок/ошибка): <b>{failed_count}</b>",
            reply_markup=admin_back_kb(),
            parse_mode="HTML",
        )

    # --- ПОЛЬЗОВАТЕЛЬСКОЕ МЕНЮ, ТАРИФЫ, ОПЛАТА STARS, ПАРТНЁРКА ---
    @target_dp.message(CommandStart())
    async def cmd_start(message: types.Message, command: CommandObject):
        user_id = message.from_user.id
        register_user(message.from_user, source_bot=source_bot)
        clear_states(source_bot, user_id)

        if command.args and command.args.startswith("ref_"):
            try:
                referrer_id = int(command.args.replace("ref_", "", 1))
                if clone_owner_id is None or referrer_id == clone_owner_id:
                    register_referral(user_id, referrer_id, source_bot=source_bot)
            except ValueError:
                pass
        elif clone_owner_id is not None and user_id != clone_owner_id:
            register_referral(user_id, clone_owner_id, source_bot=source_bot)

        kb = build_main_menu_kb(user_id, clone_owner_id)
        caption = build_start_text(user_id, current_bot_username, clone_owner_id)
        if WELCOME_PHOTO_PATH and os.path.isfile(WELCOME_PHOTO_PATH):
            sent_msg = await message.answer_photo(
                photo=FSInputFile(WELCOME_PHOTO_PATH),
                caption=caption,
                reply_markup=kb,
                parse_mode="HTML",
            )
        else:
            sent_msg = await message.answer(
                caption,
                reply_markup=kb,
                parse_mode="HTML",
            )

        try:
            await target_bot.pin_chat_message(
                chat_id=message.chat.id,
                message_id=sent_msg.message_id,
                disable_notification=True,
            )
        except Exception as e:
            logging.warning(f"Не удалось закрепить стартовое сообщение у {user_id}: {e}")

    @target_dp.callback_query(F.data == "back_main")
    async def cb_back_main(call: types.CallbackQuery):
        clear_states(source_bot, call.from_user.id)
        await show_menu_screen(
            target_bot,
            call,
            build_start_text(call.from_user.id, current_bot_username, clone_owner_id),
            reply_markup=build_main_menu_kb(call.from_user.id, clone_owner_id),
        )
        await call.answer()

    @target_dp.callback_query(F.data == "delete_msg")
    async def cb_delete_msg(call: types.CallbackQuery):
        if call.message:
            try:
                await call.message.delete()
            except Exception as e:
                logging.warning(f"Не удалось удалить сообщение: {e}")
        await call.answer()

    @target_dp.callback_query(F.data == "guide")
    async def cb_guide(call: types.CallbackQuery):
        tag = f"@{current_bot_username}" if current_bot_username else "@Veylt_bot"
        text = (
            "📖 <b>Инструкция:</b>\n\n"
            "1. Активируйте пробный период или подписку.\n"
            f"2. Скопируйте название бота <code>{html.escape(tag)}</code>\n"
            "3. Зайдите в профиль-изменить-автоматизация чатов-в поле встваьте название бота и нажмите добавить"
        )
        await show_menu_screen(target_bot, call, text, reply_markup=back_kb())
        await call.answer()

    @target_dp.callback_query(F.data == "activate_trial")
    async def cb_activate_trial(call: types.CallbackQuery):
        user_id = call.from_user.id
        _, trial_used = get_subscription_info(user_id)
        if trial_used:
            await call.answer("Пробный период уже был использован.", show_alert=True)
            return

        new_exp = extend_subscription(user_id, TRIAL_DAYS, mark_trial=True)
        await show_menu_screen(
            target_bot,
            call,
            f"✅ <b>Пробный период на {TRIAL_DAYS} дня активирован!</b>\n"
            f"⏳ Активен до: <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>",
            reply_markup=build_main_menu_kb(user_id, clone_owner_id),
        )
        await call.answer()

    @target_dp.callback_query(F.data == "my_sub")
    async def cb_my_sub(call: types.CallbackQuery):
        user_id = call.from_user.id
        expires_at, _ = get_subscription_info(user_id)
        if expires_at and expires_at > datetime.now():
            status_text = (
                f"✅ <b>Подписка активна</b>\n"
                f"⏳ Действует до: <b>{expires_at.strftime('%d.%m.%Y %H:%M')}</b>"
            )
        else:
            status_text = "❌ <b>Подписка не активна</b>"
        await show_menu_screen(target_bot, call, status_text, reply_markup=back_kb())
        await call.answer()

    if is_main_bot:
        @target_dp.callback_query(F.data == "earn_stars")
        async def cb_earn_stars(call: types.CallbackQuery):
            tag = f"@{current_bot_username}" if current_bot_username else "@Veylt_bot"
            text = (
                f"нажмите на название бота — <code>{html.escape(tag)}</code>\n"
                "партнерская программа\n"
                "участвовать\n"
                f"за каждого пользователя купивший подписку получите {PARTNER_SHARE_PERCENT}% звезд от стоимости покупки"
            )
            await call.message.answer(text, reply_markup=delete_back_kb(), parse_mode="HTML")
            await call.answer()

        @target_dp.callback_query(F.data == "tariffs")
        async def cb_tariffs(call: types.CallbackQuery):
            tariffs = get_tariffs()
            text = (
                "⭐️ <b>Выберите тариф (оплата в Telegram Stars):</b>\n\n"
                "В подписку входит доступ к функциям отслеживания удалённых/изменённых сообщений "
                "и перехвата медиа в подключённом бизнес-аккаунте.\n"
                f"• 7 дней — <b>{tariffs['7']['price_stars']} ⭐️</b>\n"
                f"• 30 дней — <b>{tariffs['30']['price_stars']} ⭐️</b>\n"
                f"• 90 дней — <b>{tariffs['90']['price_stars']} ⭐️</b>"
            )
            await show_menu_screen(target_bot, call, text, reply_markup=tariffs_kb())
            await call.answer()

        @target_dp.callback_query(F.data.startswith("buy_"))
        async def cb_buy_tariff(call: types.CallbackQuery):
            tariff_key = call.data.replace("buy_", "", 1)
            tariffs = get_tariffs()
            tariff = tariffs.get(tariff_key)
            if not tariff:
                await call.answer("Тариф не найден.", show_alert=True)
                return

            tag = f"@{current_bot_username}" if current_bot_username else "@Veylt_bot"
            price_stars = int(tariff["price_stars"])
            await target_bot.send_invoice(
                chat_id=call.from_user.id,
                title=f"Подписка «{tariff['title']}»",
                description=f"Доступ к функциям {tag} на {tariff['days']} дн.",
                payload=f"tariff:{tariff_key}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label=tariff["title"], amount=price_stars)],
            )
            await call.answer()

        @target_dp.pre_checkout_query()
        async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
            await pre_checkout_query.answer(ok=True)

        @target_dp.message(F.successful_payment)
        async def on_successful_payment(message: types.Message):
            sp = message.successful_payment
            if not sp or not message.from_user:
                return

            payload = sp.invoice_payload or ""
            if not payload.startswith("tariff:"):
                return

            tariff_key = payload.replace("tariff:", "", 1)
            tariff = get_tariffs().get(tariff_key)
            if not tariff:
                return

            user_id = message.from_user.id
            new_expires = extend_subscription(user_id, tariff["days"])
            await process_partner_reward(user_id, int(sp.total_amount))

            await message.answer(
                f"✅ <b>Оплата в Stars прошла! Подписка оформлена и выдана.</b>\n"
                f"• Тариф: <b>{tariff['title']}</b> ({sp.total_amount} ⭐️)\n"
                f"• Действует до: <b>{new_expires.strftime('%d.%m.%Y %H:%M')}</b>",
                reply_markup=build_main_menu_kb(user_id, clone_owner_id),
                parse_mode="HTML",
            )


# --- ЗАПУСК БОТОВ-КОПИЙ И ОСНОВНОГО БОТА ---
async def run_single_clone_bot(token: str, clone_owner_id: int, clone_username: str):
    fresh_owner = get_clone_owner_id_by_token(token)
    if fresh_owner is not None:
        clone_owner_id = fresh_owner

    c_bot = Bot(token=token)
    c_dp = Dispatcher()
    source_key = clone_username or f"clone_{clone_owner_id}"

    register_bot_handlers(
        target_dp=c_dp,
        target_bot=c_bot,
        source_bot=source_key,
        clone_owner_id=clone_owner_id,
        current_bot_username=clone_username,
    )

    while True:
        try:
            await c_bot.delete_webhook(drop_pending_updates=True)
            await c_dp.start_polling(c_bot)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.warning(f"Бот-копия @{clone_username} перезапустится через 5 сек: {e}")
            await asyncio.sleep(5)
    try:
        await c_bot.session.close()
    except Exception:
        pass


def start_clone_bot_task(token: str, clone_owner_id: int, clone_username: str):
    if token in running_clone_tasks and not running_clone_tasks[token].done():
        return
    running_clone_tasks[token] = asyncio.create_task(
        run_single_clone_bot(token, clone_owner_id, clone_username)
    )


async def main():
    global bot_username
    me = await bot.get_me()
    bot_username = me.username or ""

    register_bot_handlers(
        target_dp=dp,
        target_bot=bot,
        source_bot="main",
        clone_owner_id=None,
        current_bot_username=bot_username,
    )

    for c_token, c_owner_id, c_uname in get_all_active_clone_bots():
        start_clone_bot_task(c_token, c_owner_id, c_uname)

    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"Сбой бота, перезапуск через 5 сек: {e}")
            await asyncio.sleep(5)

    for task in running_clone_tasks.values():
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
