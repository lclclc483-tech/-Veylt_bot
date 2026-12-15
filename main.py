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

# ID администраторов через запятую в .env (например: ADMIN_IDS=123456789,987654321)
raw_admin_ids = os.getenv("ADMIN_IDS", "6308727093").strip()
ADMIN_IDS: set[int] = {
    int(x.strip()) for x in raw_admin_ids.split(",") if x.strip().isdigit()
}

# Путь к приветственному фото (отправляется вместе с приветственным текстом одним сообщением)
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

# Состояния пользователей и админа
waiting_for_broadcast: set[int] = set()
waiting_for_gift: set[int] = set()
waiting_for_price_tariff: dict[int, str] = {}
waiting_for_chat_search: dict[int, tuple[int, int]] = {}  # viewer_id -> (owner_id, chat_id)
waiting_for_clone_token: set[int] = set()

# --- БАЗА ДАННЫХ (SQLite) ---
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    full_name TEXT,
    joined_at TEXT
)
""")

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
    is_archived INTEGER DEFAULT 0
)
""")

cursor.execute("PRAGMA table_info(chat_history)")
_existing_cols = {row[1] for row in cursor.fetchall()}
if "is_archived" not in _existing_cols:
    cursor.execute("ALTER TABLE chat_history ADD COLUMN is_archived INTEGER DEFAULT 0")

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
    owner_id INTEGER
)
""")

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
    referrer_id INTEGER
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS partner_earnings (
    referrer_id INTEGER PRIMARY KEY,
    earned_stars INTEGER DEFAULT 0,
    paid_buyers_count INTEGER DEFAULT 0
)
""")

cursor.execute("""
INSERT OR IGNORE INTO connections (connection_id, owner_id)
SELECT DISTINCT connection_id, owner_id
FROM chat_history
WHERE connection_id IS NOT NULL AND connection_id != '' AND owner_id IS NOT NULL
""")
conn.commit()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def clear_user_states(user_id: int):
    waiting_for_broadcast.discard(user_id)
    waiting_for_gift.discard(user_id)
    waiting_for_price_tariff.pop(user_id, None)
    waiting_for_chat_search.pop(user_id, None)
    waiting_for_clone_token.discard(user_id)


def get_referral_link(user_id: int) -> str:
    uname = bot_username or "Veylt_bot"
    return f"https://t.me/{uname}?start=ref_{user_id}"


def get_user_clone_bots(owner_id: int) -> list[tuple[str, str, int]]:
    """Возвращает (token, bot_username, is_active) для владельца."""
    cursor.execute(
        "SELECT token, COALESCE(bot_username, ''), COALESCE(is_active, 1) FROM clone_bots WHERE owner_id = ? ORDER BY rowid DESC",
        (owner_id,),
    )
    return cursor.fetchall()


def get_all_active_clone_bots() -> list[tuple[str, int, str]]:
    """Возвращает (token, owner_id, bot_username)."""
    cursor.execute(
        "SELECT token, owner_id, COALESCE(bot_username, '') FROM clone_bots WHERE is_active = 1 AND owner_id IS NOT NULL"
    )
    return cursor.fetchall()


def can_view_owner(viewer_id: int, owner_id: int) -> bool:
    """
    Админ видит всех.
    Обычный пользователь видит:
    - тех, кого пригласил по своей ссылке (referrals.referrer_id = viewer_id),
    - тех, кто подключился через бота-копию, привязанного к viewer_id (clone_bots.owner_id = viewer_id),
    - и свой аккаунт.
    """
    if is_admin(viewer_id) or viewer_id == owner_id:
        return True

    cursor.execute(
        "SELECT 1 FROM referrals WHERE invited_id = ? AND referrer_id = ?",
        (owner_id, viewer_id),
    )
    if cursor.fetchone():
        return True

    cursor.execute(
        "SELECT 1 FROM clone_bots WHERE owner_id = ? AND owner_id = ?",
        (viewer_id, owner_id),
    )
    return cursor.fetchone() is not None


def get_invited_count(referrer_id: int) -> int:
    cursor.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (referrer_id,))
    return cursor.fetchone()[0]


def is_live_notify_enabled() -> bool:
    cursor.execute("SELECT value FROM admin_settings WHERE key = 'live_notify'")
    row = cursor.fetchone()
    return bool(row and row[0] == "1")


def toggle_live_notify() -> bool:
    new_val = "0" if is_live_notify_enabled() else "1"
    cursor.execute(
        """
        INSERT INTO admin_settings (key, value) VALUES ('live_notify', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (new_val,),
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
    chat_id: int,
    chunks: list[str],
    last_reply_markup: InlineKeyboardMarkup | None = None,
):
    for idx, part in enumerate(chunks):
        is_last = idx == len(chunks) - 1
        await bot.send_message(
            chat_id,
            part,
            reply_markup=last_reply_markup if is_last else None,
            parse_mode="HTML",
        )


async def show_menu_screen(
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
                await bot.send_message(
                    call.from_user.id,
                    single_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                )
        except Exception:
            await bot.send_message(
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
    await send_long_text_chunks(target_chat_id, parts, last_reply_markup=reply_markup)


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


def register_user(user: types.User | None):
    if not user:
        return
    cursor.execute(
        """
        INSERT INTO users (user_id, username, full_name, joined_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            full_name = excluded.full_name
        """,
        (
            user.id,
            user.username or "",
            user.full_name or "",
            datetime.now().isoformat(),
        ),
    )
    conn.commit()


def find_user_by_username(raw_username: str) -> tuple[int, str, str] | None:
    clean = raw_username.strip().lstrip("@").lower()
    if not clean:
        return None
    cursor.execute(
        "SELECT user_id, username, full_name FROM users WHERE LOWER(username) = ?",
        (clean,),
    )
    return cursor.fetchone()


def get_all_user_ids() -> list[int]:
    cursor.execute("SELECT user_id FROM users")
    return [row[0] for row in cursor.fetchall()]


def get_viewable_owners(viewer_id: int) -> list[tuple[int, str, str, int, int]]:
    """Возвращает доступные пользователю аккаунты: (owner_id, username, full_name, chats_count, unread_count)."""
    if is_admin(viewer_id):
        cursor.execute("""
            SELECT
                all_owners.owner_id,
                COALESCE(u.username, ''),
                COALESCE(u.full_name, ''),
                COALESCE((SELECT COUNT(DISTINCT ch.chat_id) FROM chat_history ch WHERE ch.owner_id = all_owners.owner_id), 0),
                COALESCE((SELECT COUNT(*) FROM chat_history ch2 WHERE ch2.owner_id = all_owners.owner_id AND ch2.is_archived = 0), 0)
            FROM (
                SELECT DISTINCT owner_id FROM connections WHERE owner_id IS NOT NULL
                UNION
                SELECT DISTINCT owner_id FROM chat_history WHERE owner_id IS NOT NULL
            ) all_owners
            LEFT JOIN users u ON u.user_id = all_owners.owner_id
            ORDER BY 5 DESC, all_owners.owner_id DESC
        """)
        return cursor.fetchall()

    cursor.execute("""
        SELECT
            allowed.owner_id,
            COALESCE(u.username, ''),
            COALESCE(u.full_name, ''),
            COALESCE((SELECT COUNT(DISTINCT ch.chat_id) FROM chat_history ch WHERE ch.owner_id = allowed.owner_id), 0),
            COALESCE((SELECT COUNT(*) FROM chat_history ch2 WHERE ch2.owner_id = allowed.owner_id AND ch2.is_archived = 0), 0)
        FROM (
            SELECT invited_id AS owner_id FROM referrals WHERE referrer_id = ?
            UNION
            SELECT ? AS owner_id
        ) allowed
        LEFT JOIN users u ON u.user_id = allowed.owner_id
        WHERE
            allowed.owner_id IN (SELECT DISTINCT owner_id FROM connections WHERE owner_id IS NOT NULL)
            OR allowed.owner_id IN (SELECT DISTINCT owner_id FROM chat_history WHERE owner_id IS NOT NULL)
        ORDER BY 5 DESC, allowed.owner_id DESC
    """, (viewer_id, viewer_id))
    return cursor.fetchall()


def get_owner_chats(owner_id: int) -> list[tuple[int, str, str, int, int]]:
    """Возвращает (chat_id, chat_title, peer_label, unread_count, archived_count)."""
    cursor.execute("""
        SELECT
            chat_id,
            MAX(chat_title) AS title,
            MAX(CASE WHEN peer_label != '' THEN peer_label ELSE '' END) AS peer,
            SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END) AS unread_cnt,
            SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END) AS arch_cnt
        FROM chat_history
        WHERE owner_id = ?
        GROUP BY chat_id
        ORDER BY unread_cnt DESC, MAX(id) DESC
    """, (owner_id,))
    return cursor.fetchall()


def get_chat_messages_page(
    owner_id: int,
    chat_id: int,
    is_archived: int,
    page: int,
    per_page: int = 8,
) -> tuple[list[tuple], int]:
    """Возвращает сообщения в хронологическом порядке (от ранних к поздним: id ASC)."""
    cursor.execute(
        "SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND is_archived = ?",
        (owner_id, chat_id, is_archived),
    )
    total = cursor.fetchone()[0]
    offset = page * per_page
    cursor.execute("""
        SELECT id, sender_label, recipient_label, text, media_type, created_at
        FROM chat_history
        WHERE owner_id = ? AND chat_id = ? AND is_archived = ?
        ORDER BY id ASC
        LIMIT ? OFFSET ?
    """, (owner_id, chat_id, is_archived, per_page, offset))
    return cursor.fetchall(), total


def archive_chat_messages(owner_id: int, chat_id: int, max_id: int | None = None) -> int:
    if max_id is not None:
        cursor.execute(
            """
            UPDATE chat_history
            SET is_archived = 1
            WHERE owner_id = ? AND chat_id = ? AND is_archived = 0 AND id <= ?
            """,
            (owner_id, chat_id, max_id),
        )
    else:
        cursor.execute(
            """
            UPDATE chat_history
            SET is_archived = 1
            WHERE owner_id = ? AND chat_id = ? AND is_archived = 0
            """,
            (owner_id, chat_id),
        )
    updated = cursor.rowcount
    conn.commit()
    return updated


def search_chat_messages(owner_id: int, chat_id: int, query_text: str, limit: int = 20) -> list[tuple]:
    pattern = f"%{query_text.strip()}%"
    cursor.execute("""
        SELECT sender_label, recipient_label, text, media_type, created_at, is_archived
        FROM chat_history
        WHERE owner_id = ? AND chat_id = ? AND text LIKE ?
        ORDER BY id ASC
        LIMIT ?
    """, (owner_id, chat_id, pattern, limit))
    return cursor.fetchall()


def export_chat_history_txt(owner_id: int, chat_id: int) -> str:
    cursor.execute("""
        SELECT sender_label, recipient_label, text, media_type, created_at
        FROM chat_history
        WHERE owner_id = ? AND chat_id = ?
        ORDER BY id ASC
    """, (owner_id, chat_id))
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


def get_admin_stats() -> dict:
    now_iso = datetime.now().isoformat()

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

    cursor.execute("SELECT COUNT(*) FROM connections")
    total_connections = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM messages")
    saved_messages = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM chat_history WHERE is_archived = 0")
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
        "total_connections": total_connections,
        "saved_messages": saved_messages,
        "unread_chat_msgs": unread_chat_msgs,
        "total_referrals": total_referrals,
        "active_clones": active_clones,
        "total_partner_stars": total_partner_stars,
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


def register_referral(invited_id: int, referrer_id: int):
    if invited_id == referrer_id:
        return
    cursor.execute("SELECT referrer_id FROM referrals WHERE invited_id = ?", (invited_id,))
    if cursor.fetchone():
        return

    cursor.execute(
        "INSERT INTO referrals (invited_id, referrer_id) VALUES (?, ?)",
        (invited_id, referrer_id),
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


# --- КЛАВИАТУРЫ ---
def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    _, trial_used = get_subscription_info(user_id)
    buttons = []
    if not trial_used:
        buttons.append([
            InlineKeyboardButton(
                text=f"🎁 Пробный доступ ({TRIAL_DAYS} дня бесплатно)",
                callback_data="activate_trial",
            )
        ])
    buttons.extend([
        [InlineKeyboardButton(text="⭐️ Купить подписку (Stars)", callback_data="tariffs")],
        [InlineKeyboardButton(text="🤖 Подключить бота-копию", callback_data="connect_clone")],
        [InlineKeyboardButton(text="👥 Мои приглашённые и чаты", callback_data="ref_owners")],
        [InlineKeyboardButton(text="⭐️ Заработать звёзды", callback_data="earn_stars")],
        [InlineKeyboardButton(text="📊 Моя подписка", callback_data="my_sub")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="guide")],
    ])
    if is_admin(user_id):
        buttons.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_panel_kb() -> InlineKeyboardMarkup:
    live_status = "ВКЛ 🔔" if is_live_notify_enabled() else "ВЫКЛ 🔕"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📈 Полная статистика", callback_data="admin_stats")],
            [InlineKeyboardButton(text="👥 Подключённые аккаунты", callback_data="admin_owners")],
            [InlineKeyboardButton(text=f"Уведомления о новых: {live_status}", callback_data="admin_toggle_live")],
            [InlineKeyboardButton(text="⭐️ Настроить цены (Stars)", callback_data="admin_prices")],
            [InlineKeyboardButton(text="🎁 Подарить подписку", callback_data="admin_gift")],
            [InlineKeyboardButton(text="📣 Сделать рассылку", callback_data="admin_broadcast")],
            [InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")],
        ]
    )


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


# --- РАБОТА С МЕДИА, ОТПРАВИТЕЛЕМ/ПОЛУЧАТЕЛЕМ И АРХИВОМ В ТГ-КАНАЛ ---
def format_user_label(user: types.User | None) -> str:
    if not user:
        return "Неизвестный"
    uname = f" (@{user.username})" if user.username else ""
    return f"{user.full_name}{uname}"


def resolve_sender_and_recipient(message: types.Message, owner_id: int) -> tuple[str, str, str]:
    """Возвращает (sender_label, recipient_label, peer_label)."""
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
    """Скачивает медиа в оперативную память и отправляет в нужный чат/канал."""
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
):
    """Отправляет все медиа (включая одноразовые) в архивный канал с отправителем и получателем."""
    if not ARCHIVE_CHANNEL_ID:
        return

    ephemeral_tag = "\n🔥 <b>Одноразовое / защищённое медиа</b>" if is_ephemeral_message(message) else ""
    chat_title = message.chat.title or message.chat.full_name or ""
    msg_caption = message.caption or ""

    header = f"<b>[{media_type}]</b> {html.escape(chat_title)}{ephemeral_tag}".strip()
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


async def notify_admins_live_message(
    owner_id: int,
    chat_id: int,
    sender_label: str,
    text_content: str,
    media_type: str | None,
    created_at: str,
):
    if not is_live_notify_enabled() or not ADMIN_IDS:
        return

    m_tag = f" [{media_type}]" if media_type else ""
    body = html.escape(text_content) if text_content else "<i>[без текста]</i>"
    note = (
        f"🕒 {html.escape(created_at)}{m_tag}\n"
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
    for aid in ADMIN_IDS:
        try:
            await send_long_text_chunks(aid, parts, last_reply_markup=kb)
        except Exception:
            pass


# --- ОБЩАЯ ЛОГИКА БИЗНЕС-СОБЫТИЙ ДЛЯ ОСНОВНОГО БОТА И БОТОВ-КОПИЙ ---
async def handle_business_connect_event(active_bot: Bot, connection: types.BusinessConnection):
    register_user(connection.user)
    cursor.execute(
        "INSERT OR REPLACE INTO connections (connection_id, owner_id) VALUES (?, ?)",
        (connection.id, connection.user.id),
    )
    conn.commit()
    if connection.is_enabled:
        if is_subscription_active(connection.user.id):
            txt = "✅ Бизнес-аккаунт подключен. Отслеживание активно!"
        else:
            txt = (
                "✅ Бизнес-аккаунт подключен.\n"
                "⚠️ Активируйте пробный период или подписку в меню бота, чтобы получать уведомления."
            )
        await active_bot.send_message(connection.user.id, txt)


async def handle_business_message_event(active_bot: Bot, message: types.Message):
    conn_id = message.business_connection_id
    cursor.execute("SELECT owner_id FROM connections WHERE connection_id = ?", (conn_id,))
    row = cursor.fetchone()
    if not row:
        bc = await active_bot.get_business_connection(conn_id)
        owner_id = bc.user.id
        register_user(bc.user)
        cursor.execute(
            "INSERT OR REPLACE INTO connections (connection_id, owner_id) VALUES (?, ?)",
            (conn_id, owner_id),
        )
        conn.commit()
    else:
        owner_id = row[0]

    media_type, file_id = get_media_info(message)
    sender_label, recipient_label, peer_label = resolve_sender_and_recipient(message, owner_id)
    chat_title = message.chat.title or message.chat.full_name or ""
    text_content = message.text or message.caption or ""
    created_at_str = datetime.now().strftime("%d.%m.%Y %H:%M")

    cursor.execute("""
        INSERT INTO chat_history (
            owner_id, connection_id, chat_id, chat_title, peer_label,
            sender_label, recipient_label, message_id, text, media_type, file_id, created_at, is_archived
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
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
    ))
    conn.commit()

    if media_type and file_id:
        await archive_media_to_channel(
            source_bot=active_bot,
            message=message,
            media_type=media_type,
            file_id=file_id,
            sender_label=sender_label,
            recipient_label=recipient_label,
        )

    await notify_admins_live_message(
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
            await send_media_via_bot(active_bot, owner_id, r_type, r_file_id, caption=caption, footer=footer)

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


async def handle_edited_business_message_event(active_bot: Bot, message: types.Message):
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
        await active_bot.send_message(owner_id, report, parse_mode="HTML")

        cursor.execute("""
            UPDATE messages SET text = ?
            WHERE connection_id = ? AND chat_id = ? AND message_id = ?
        """, (new_text, conn_id, message.chat.id, message.message_id))
        conn.commit()


async def handle_deleted_business_messages_event(active_bot: Bot, deleted: types.BusinessMessagesDeleted):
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
                await send_media_via_bot(active_bot, owner_id, media_type, file_id, caption=header)
            else:
                await active_bot.send_message(owner_id, header, parse_mode="HTML")

            cursor.execute("""
                DELETE FROM messages WHERE connection_id = ? AND chat_id = ? AND message_id = ?
            """, (conn_id, deleted.chat.id, msg_id))
            conn.commit()


# --- БИЗНЕС-ОБРАБОТЧИКИ ОСНОВНОГО БОТА ---
@dp.business_connection()
async def on_business_connect(connection: types.BusinessConnection):
    await handle_business_connect_event(bot, connection)


@dp.business_message()
async def on_business_message(message: types.Message):
    await handle_business_message_event(bot, message)


@dp.edited_business_message()
async def on_edited_message(message: types.Message):
    await handle_edited_business_message_event(bot, message)


@dp.deleted_business_messages()
async def on_deleted_messages(deleted: types.BusinessMessagesDeleted):
    await handle_deleted_business_messages_event(bot, deleted)


# --- БОТ-КОПИЯ: БЕЗ ИНФОРМАЦИИ О ЧТЕНИИ ЧАТОВ И БЕЗ РЕФЕРАЛЬНОЙ ССЫЛКИ ---
def clone_menu_text() -> str:
    return (
        "<b>Veylt_bot 👁‍🗨</b>\n"
        "Покажет, что удалили, изменили или скрыли\n\n"
        "<b>Возможности</b>\n"
        "- сохраняет удалённые сообщения\n"
        "- показывает правки (было / стало)\n"
        "- ловит исчезающие фото и видео (одноразовые)\n"
        "- работает 24/7, даже когда вы оффлайн\n\n"
        "<b>Ваши данные под защитой</b>\n"
        "Шифрование · Автоудаление · Полный контроль"
    )


def clone_menu_kb(clone_owner_id: int) -> InlineKeyboardMarkup:
    _, trial_used = get_subscription_info(clone_owner_id)
    buttons = []
    if not trial_used:
        buttons.append([
            InlineKeyboardButton(
                text=f"🎁 Пробный доступ ({TRIAL_DAYS} дня бесплатно)",
                callback_data="clone_trial",
            )
        ])
    buttons.append([InlineKeyboardButton(text="📖 Инструкция", callback_data="clone_guide")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def run_single_clone_bot(token: str, clone_owner_id: int, clone_username: str):
    """Запускает polling для бота-копии и привязывает его пользователей/чаты к clone_owner_id."""
    c_bot = Bot(token=token)
    c_dp = Dispatcher()

    @c_dp.message(CommandStart())
    async def c_start(message: types.Message):
        invited_user = message.from_user
        register_user(invited_user)
        if invited_user and invited_user.id != clone_owner_id:
            register_referral(invited_user.id, clone_owner_id)

        kb = clone_menu_kb(clone_owner_id)
        if WELCOME_PHOTO_PATH and os.path.isfile(WELCOME_PHOTO_PATH):
            await message.answer_photo(
                photo=FSInputFile(WELCOME_PHOTO_PATH),
                caption=clone_menu_text(),
                reply_markup=kb,
                parse_mode="HTML",
            )
        else:
            await message.answer(clone_menu_text(), reply_markup=kb, parse_mode="HTML")

    @c_dp.callback_query(F.data == "clone_guide")
    async def c_guide(call: types.CallbackQuery):
        c_tag = f"@{clone_username}" if clone_username else "бота"
        txt = (
            "📖 <b>Инструкция:</b>\n\n"
            f"1. Скопируйте название бота {html.escape(c_tag)}\n"
            "2. Зайдите в профиль — изменить — автоматизация чатов — вставьте название бота и нажмите добавить."
        )
        try:
            if call.message and call.message.photo:
                await call.message.edit_caption(caption=txt, parse_mode="HTML")
            elif call.message:
                await call.message.edit_text(txt, parse_mode="HTML")
        except Exception:
            await call.message.answer(txt, parse_mode="HTML")
        await call.answer()

    @c_dp.callback_query(F.data == "clone_trial")
    async def c_trial(call: types.CallbackQuery):
        _, trial_used = get_subscription_info(clone_owner_id)
        if trial_used:
            await call.answer("Пробный период уже активирован.", show_alert=True)
            return
        new_exp = extend_subscription(clone_owner_id, TRIAL_DAYS, mark_trial=True)
        await call.message.answer(
            f"✅ Пробный период активирован до <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>.",
            parse_mode="HTML",
        )
        await call.answer()

    @c_dp.business_connection()
    async def c_biz_connect(connection: types.BusinessConnection):
        register_user(connection.user)
        if connection.user.id != clone_owner_id:
            register_referral(connection.user.id, clone_owner_id)
        cursor.execute(
            "INSERT OR REPLACE INTO connections (connection_id, owner_id) VALUES (?, ?)",
            (connection.id, connection.user.id),
        )
        conn.commit()
        if connection.is_enabled:
            await c_bot.send_message(connection.user.id, "✅ Бизнес-аккаунт подключен. Отслеживание активно!")

    @c_dp.business_message()
    async def c_biz_msg(message: types.Message):
        if message.from_user and message.from_user.id != clone_owner_id:
            register_referral(message.from_user.id, clone_owner_id)
        await handle_business_message_event(c_bot, message)

    @c_dp.edited_business_message()
    async def c_biz_edit(message: types.Message):
        await handle_edited_business_message_event(c_bot, message)

    @c_dp.deleted_business_messages()
    async def c_biz_del(deleted: types.BusinessMessagesDeleted):
        await handle_deleted_business_messages_event(c_bot, deleted)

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


# --- ПОДКЛЮЧЕНИЕ ТОКЕНА БОТА-КОПИИ ПОЛЬЗОВАТЕЛЕМ ---
@dp.callback_query(F.data == "connect_clone")
async def cb_connect_clone(call: types.CallbackQuery):
    user_id = call.from_user.id
    clear_user_states(user_id)
    waiting_for_clone_token.add(user_id)

    user_clones = get_user_clone_bots(user_id)
    clones_lines = []
    for _, c_uname, is_act in user_clones:
        status = "активен" if is_act else "выключен"
        tag = f"@{c_uname}" if c_uname else "бот"
        clones_lines.append(f"• {html.escape(tag)} ({status})")

    clones_block = "\n\n<b>Ваши подключённые боты:</b>\n" + "\n".join(clones_lines) if clones_lines else ""
    text = (
        "🤖 <b>Подключение бота-копии</b>\n\n"
        "Отправьте новым сообщением токен вашего бота от @BotFather.\n"
        "Бот подключит его к общей базе и запустит в работу."
        f"{clones_block}"
    )
    await show_menu_screen(call, text, reply_markup=back_kb())
    await call.answer()


@dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_clone_token)
async def handle_clone_token_input(message: types.Message):
    user_id = message.from_user.id
    raw_token = (message.text or "").strip()

    if not re.match(r"^\d+:[A-Za-z0-9_-]{20,}$", raw_token):
        await message.answer(
            "⚠️ Некорректный формат токена. Отправьте токен от @BotFather:",
            reply_markup=back_kb(),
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
    """, (raw_token, user_id, c_uname, datetime.now().isoformat()))
    conn.commit()

    start_clone_bot_task(raw_token, user_id, c_uname)

    tag = f"@{c_uname}" if c_uname else "Бот"
    await message.answer(
        f"✅ <b>{html.escape(tag)}</b> подключён к базе и запущен!",
        reply_markup=main_menu_kb(user_id),
        parse_mode="HTML",
    )


# --- ПРОСМОТР ПОДКЛЮЧЁННЫХ АККАУНТОВ И ЧАТОВ (ДЛЯ АДМИНА И ПРИГЛАШАЮЩИХ ПОЛЬЗОВАТЕЛЕЙ) ---
@dp.callback_query(F.data == "admin_toggle_live")
async def cb_admin_toggle_live(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    enabled = toggle_live_notify()
    await show_menu_screen(
        call,
        "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
        reply_markup=admin_panel_kb(),
    )
    await call.answer(f"Уведомления о новых: {'ВКЛ' if enabled else 'ВЫКЛ'}")


async def _render_owners_list(call: types.CallbackQuery, admin_mode: bool):
    viewer_id = call.from_user.id
    clear_user_states(viewer_id)
    owners = get_viewable_owners(viewer_id)

    if admin_mode:
        empty_text = "👥 <b>Подключённые аккаунты</b>\n\nПока ни один пользователь не подключил бота."
        header = "👥 <b>Подключённые аккаунты</b>\n"
        back_btn = InlineKeyboardButton(text="◀️ В админ-панель", callback_data="admin_panel")
    else:
        invited_cnt = get_invited_count(viewer_id)
        ref_link = get_referral_link(viewer_id)
        header = (
            "👥 <b>Мои приглашённые и чаты</b>\n"
            f"Ваша личная ссылка: <code>{html.escape(ref_link)}</code>\n"
            f"Приглашено пользователей: <b>{invited_cnt}</b>\n"
        )
        empty_text = header + "\nПока никто из приглашённых не подключил бизнес-аккаунт."
        back_btn = InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")

    if not owners:
        await show_menu_screen(
            call,
            empty_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[back_btn]]),
        )
        await call.answer()
        return

    lines = [header]
    kb_rows: list[list[InlineKeyboardButton]] = []
    for owner_id, uname, fname, _, unread_cnt in owners:
        label = clean_display_name(fname) or (f"@{uname}" if uname else "Пользователь")
        if uname and uname.lower() not in label.lower():
            label = f"{label} (@{uname})"
        badge = f" ({unread_cnt} новых)" if unread_cnt > 0 else ""
        lines.append(f"• {html.escape(label)}{badge}")
        kb_rows.append([
            InlineKeyboardButton(
                text=f"{label[:26]}{badge}",
                callback_data=f"adm_u_{owner_id}_{1 if admin_mode else 0}",
            )
        ])
    kb_rows.append([back_btn])

    await show_menu_screen(call, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await call.answer()


@dp.callback_query(F.data == "admin_owners")
async def cb_admin_owners(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await _render_owners_list(call, admin_mode=True)


@dp.callback_query(F.data == "ref_owners")
async def cb_ref_owners(call: types.CallbackQuery):
    await _render_owners_list(call, admin_mode=False)


@dp.callback_query(F.data.startswith("adm_u_"))
async def cb_owner_chats(call: types.CallbackQuery):
    clear_user_states(call.from_user.id)
    parts = call.data.replace("adm_u_", "", 1).split("_")
    if not parts[0].isdigit():
        await call.answer("Некорректные данные.", show_alert=True)
        return
    owner_id = int(parts[0])
    admin_mode = len(parts) > 1 and parts[1] == "1"

    if admin_mode and not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    if not can_view_owner(call.from_user.id, owner_id):
        await call.answer("Нет доступа к этому аккаунту.", show_alert=True)
        return

    chats = get_owner_chats(owner_id)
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

    back_target = "admin_owners" if (admin_mode and is_admin(call.from_user.id)) else "ref_owners"
    kb_rows.append([InlineKeyboardButton(text="◀️ К списку аккаунтов", callback_data=back_target)])
    await show_menu_screen(call, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_m_"))
async def cb_chat_messages(call: types.CallbackQuery):
    """Просмотр сообщений чата: is_archived=0 (Новые) или is_archived=1 (Архив), от ранних к поздним."""
    clear_user_states(call.from_user.id)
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

    if not can_view_owner(call.from_user.id, owner_id):
        await call.answer("Нет доступа к этому чату.", show_alert=True)
        return

    per_page = 8
    rows, total = get_chat_messages_page(owner_id, chat_id, is_archived=is_archived, page=page, per_page=per_page)
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page >= total_pages:
        page = total_pages - 1
        rows, total = get_chat_messages_page(owner_id, chat_id, is_archived=is_archived, page=page, per_page=per_page)

    cursor.execute(
        "SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND is_archived = 0",
        (owner_id, chat_id),
    )
    unread_total = cursor.fetchone()[0]
    cursor.execute(
        "SELECT COUNT(*) FROM chat_history WHERE owner_id = ? AND chat_id = ? AND is_archived = 1",
        (owner_id, chat_id),
    )
    archived_total = cursor.fetchone()[0]

    section_title = "📁 Архив" if is_archived == 1 else "🔴 Новые сообщения"
    lines = [f"<b>{section_title}</b>\n"]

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
    kb_rows.append([InlineKeyboardButton(text="◀️ К чатам", callback_data=f"adm_u_{owner_id}")])

    await show_menu_screen(call, full_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    await call.answer()


@dp.callback_query(F.data.startswith("adm_ar_"))
async def cb_archive_messages(call: types.CallbackQuery):
    """Переводит прочитанные сообщения из «Новых» в «Архив»."""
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

    if not can_view_owner(call.from_user.id, owner_id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    moved = archive_chat_messages(owner_id, chat_id, max_id=max_id_val if max_id_val > 0 else None)
    await call.answer(f"В архив: {moved}")

    call.data = f"adm_m_{owner_id}_{chat_id}_0_0"
    await cb_chat_messages(call)


@dp.callback_query(F.data.startswith("adm_sr_"))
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

    if not can_view_owner(call.from_user.id, owner_id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    clear_user_states(call.from_user.id)
    waiting_for_chat_search[call.from_user.id] = (owner_id, chat_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="◀️ Назад в чат", callback_data=f"adm_m_{owner_id}_{chat_id}_0_0")
        ]]
    )
    await show_menu_screen(
        call,
        "🔍 <b>Поиск по переписке</b>\n\nОтправьте слово или фразу:",
        reply_markup=kb,
    )
    await call.answer()


@dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_chat_search)
async def handle_chat_search(message: types.Message):
    viewer_id = message.from_user.id
    owner_id, chat_id = waiting_for_chat_search.pop(viewer_id)

    if not can_view_owner(viewer_id, owner_id):
        await message.answer("Нет доступа к этому чату.")
        return

    query_text = (message.text or "").strip()
    if not query_text:
        await message.answer("⚠️ Введите текст для поиска.")
        return

    matches = search_chat_messages(owner_id, chat_id, query_text, limit=30)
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
    await send_long_text_chunks(message.chat.id, split_telegram_text("\n".join(lines), limit=3900), last_reply_markup=kb)


@dp.callback_query(F.data.startswith("adm_ex_"))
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

    if not can_view_owner(call.from_user.id, owner_id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    txt_data = export_chat_history_txt(owner_id, chat_id).encode("utf-8")
    doc = BufferedInputFile(txt_data, filename="chat_history.txt")
    await bot.send_document(
        call.from_user.id,
        doc,
        caption="📄 История переписки",
    )
    await call.answer("Файл отправлен")


# --- АДМИН-ПАНЕЛЬ, ЦЕНЫ, ПОДАРКИ И РАССЫЛКА ---
def format_admin_stats_text() -> str:
    s = get_admin_stats()
    return (
        "📈 <b>Полная статистика бота</b>\n\n"
        f"👤 Всего пользователей: <b>{s['total_users']}</b>\n"
        f"✅ Активных подписок: <b>{s['active_subs']}</b>\n"
        f"🎁 Использовали триал: <b>{s['trial_users']}</b>\n"
        f"💼 Владельцев с бизнес-подключением: <b>{s['connected_owners']}</b>\n"
        f"🤖 Активных ботов-копий: <b>{s['active_clones']}</b>\n"
        f"🔴 Новых сообщений в чатах: <b>{s['unread_chat_msgs']}</b>\n"
        f"🗂 Сообщений в базе логов: <b>{s['saved_messages']}</b>\n"
        f"👥 Всего рефералов: <b>{s['total_referrals']}</b>\n"
        f"⭐️ Начислено партнёрских звёзд: <b>{s['total_partner_stars']} ⭐️</b>"
    )


def start_menu_text(user_id: int) -> str:
    ref_link = get_referral_link(user_id)
    return (
        "<b>Veylt_bot 👁‍🗨</b>\n"
        "Покажет, что удалили, изменили или скрыли\n\n"
        "<b>Возможности</b>\n"
        "- сохраняет удалённые сообщения\n"
        "- показывает правки (было / стало)\n"
        "- ловит исчезающие фото и видео (одноразовые)\n"
        "- работает 24/7, даже когда вы оффлайн\n\n"
        f"🔗 <b>Ваша личная ссылка:</b>\n<code>{html.escape(ref_link)}</code>\n\n"
        "<b>Ваши данные под защитой</b>\n"
        "Шифрование · Автоудаление · Полный контроль"
    )


@dp.message(Command("admin"))
async def cmd_admin(message: types.Message):
    register_user(message.from_user)
    if not is_admin(message.from_user.id):
        return
    clear_user_states(message.from_user.id)
    await message.answer(
        "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
        reply_markup=admin_panel_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "admin_panel")
async def cb_admin_panel(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    clear_user_states(call.from_user.id)
    await show_menu_screen(
        call,
        "🛠 <b>Админ-панель</b>\n\nВыберите раздел:",
        reply_markup=admin_panel_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_stats")
async def cb_admin_stats(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    await show_menu_screen(
        call,
        format_admin_stats_text(),
        reply_markup=admin_back_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_prices")
async def cb_admin_prices(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    waiting_for_price_tariff.pop(call.from_user.id, None)
    await show_menu_screen(
        call,
        "⭐️ <b>Настройка цен тарифов (в звёздах Telegram)</b>\n\n"
        "Выберите тариф, цену которого хотите изменить:",
        reply_markup=admin_prices_kb(),
    )
    await call.answer()


@dp.callback_query(F.data.startswith("setprice_"))
async def cb_select_price_tariff(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    tariff_key = call.data.replace("setprice_", "", 1)
    tariffs = get_tariffs()
    tariff = tariffs.get(tariff_key)
    if not tariff:
        await call.answer("Тариф не найден.", show_alert=True)
        return

    clear_user_states(call.from_user.id)
    waiting_for_price_tariff[call.from_user.id] = tariff_key
    await show_menu_screen(
        call,
        f"⭐️ <b>Новая цена для тарифа «{tariff['title']}»</b>\n"
        f"Текущая цена: <b>{tariff['price_stars']} ⭐️</b>\n\n"
        "Отправьте новым сообщением целое число звёзд (например: <code>100</code>):",
        reply_markup=admin_back_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_gift")
async def cb_admin_gift(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    clear_user_states(call.from_user.id)
    waiting_for_gift.add(call.from_user.id)
    await show_menu_screen(
        call,
        "🎁 <b>Подарить подписку по нику</b>\n\n"
        "Отправьте следующим сообщением ник пользователя и количество дней через пробел:\n"
        "<code>@username 30</code>\n\n"
        "Важно: пользователь должен хотя бы раз зайти в бота, чтобы его ник был в базе.",
        reply_markup=admin_back_kb(),
    )
    await call.answer()


@dp.callback_query(F.data == "admin_broadcast")
async def cb_admin_broadcast(call: types.CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Недостаточно прав.", show_alert=True)
        return
    clear_user_states(call.from_user.id)
    waiting_for_broadcast.add(call.from_user.id)
    await show_menu_screen(
        call,
        "📣 <b>Рассылка пользователям</b>\n\n"
        "Отправьте следующим сообщением текст (или пост), который нужно разослать всем пользователям из базы.\n"
        "Для отмены нажмите кнопку ниже.",
        reply_markup=admin_back_kb(),
    )
    await call.answer()


# --- ОБРАБОТЧИКИ СООБЩЕНИЙ АДМИНА ---
@dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_price_tariff)
async def handle_new_tariff_price(message: types.Message):
    admin_id = message.from_user.id
    if not is_admin(admin_id):
        waiting_for_price_tariff.pop(admin_id, None)
        return

    tariff_key = waiting_for_price_tariff.get(admin_id, "")
    raw_val = (message.text or "").strip()
    if not raw_val.isdigit() or int(raw_val) <= 0:
        await message.answer(
            "⚠️ Введите положительное целое число звёзд (например: <code>75</code>):",
            parse_mode="HTML",
        )
        return

    new_price = int(raw_val)
    if not set_tariff_price(tariff_key, new_price):
        waiting_for_price_tariff.pop(admin_id, None)
        await message.answer("⚠️ Не удалось обновить цену тарифа.")
        return

    waiting_for_price_tariff.pop(admin_id, None)
    tariff = get_tariffs()[tariff_key]
    await message.answer(
        f"✅ Цена для тарифа <b>{tariff['title']}</b> обновлена: <b>{new_price} ⭐️</b>.",
        reply_markup=admin_prices_kb(),
        parse_mode="HTML",
    )


@dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_gift)
async def handle_gift_subscription(message: types.Message):
    admin_id = message.from_user.id
    if not is_admin(admin_id):
        waiting_for_gift.discard(admin_id)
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
    target = find_user_by_username(raw_nick)
    if not target:
        await message.answer(
            f"⚠️ Пользователь <code>{raw_nick}</code> не найден в базе бота. "
            "Пусть он сначала запустит бота командой /start.",
            parse_mode="HTML",
        )
        return

    waiting_for_gift.discard(admin_id)
    target_user_id, target_username, target_name = target
    new_expires = extend_subscription(target_user_id, days)

    nick_label = f"@{target_username}" if target_username else (target_name or "Пользователь")
    await message.answer(
        f"🎁 Подписка подарена пользователю <b>{nick_label}</b> на <b>{days} дн.</b>\n"
        f"⏳ Новая дата окончания: <b>{new_expires.strftime('%d.%m.%Y %H:%M')}</b>",
        reply_markup=admin_panel_kb(),
        parse_mode="HTML",
    )

    try:
        await bot.send_message(
            target_user_id,
            f"🎁 <b>Вам подарена подписка на {days} дн.!</b>\n"
            f"⏳ Подписка активна до: <b>{new_expires.strftime('%d.%m.%Y %H:%M')}</b>",
            reply_markup=main_menu_kb(target_user_id),
            parse_mode="HTML",
        )
    except Exception as e:
        logging.warning(f"Не удалось уведомить пользователя {target_user_id} о подарке: {e}")


@dp.message(lambda msg: msg.from_user and msg.from_user.id in waiting_for_broadcast)
async def handle_broadcast_message(message: types.Message):
    admin_id = message.from_user.id
    if not is_admin(admin_id):
        waiting_for_broadcast.discard(admin_id)
        return

    waiting_for_broadcast.discard(admin_id)
    user_ids = get_all_user_ids()
    status_msg = await message.answer(
        f"⏳ Начинаю рассылку по <b>{len(user_ids)}</b> пользователям...",
        parse_mode="HTML",
    )

    sent_count = 0
    failed_count = 0

    for uid in user_ids:
        try:
            await bot.copy_message(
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


# --- ОБРАБОТЧИКИ МЕНЮ, ОПЛАТЫ STARS И ПАРТНЁРКИ ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message, command: CommandObject):
    user_id = message.from_user.id
    register_user(message.from_user)
    clear_user_states(user_id)

    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args.replace("ref_", "", 1))
            register_referral(user_id, referrer_id)
        except ValueError:
            pass

    kb = main_menu_kb(user_id)
    caption = start_menu_text(user_id)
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
        await bot.pin_chat_message(
            chat_id=message.chat.id,
            message_id=sent_msg.message_id,
            disable_notification=True,
        )
    except Exception as e:
        logging.warning(f"Не удалось закрепить стартовое сообщение у {user_id}: {e}")


@dp.callback_query(F.data == "back_main")
async def cb_back_main(call: types.CallbackQuery):
    clear_user_states(call.from_user.id)
    await show_menu_screen(
        call,
        start_menu_text(call.from_user.id),
        reply_markup=main_menu_kb(call.from_user.id),
    )
    await call.answer()


@dp.callback_query(F.data == "delete_msg")
async def cb_delete_msg(call: types.CallbackQuery):
    if call.message:
        try:
            await call.message.delete()
        except Exception as e:
            logging.warning(f"Не удалось удалить сообщение: {e}")
    await call.answer()


@dp.callback_query(F.data == "earn_stars")
async def cb_earn_stars(call: types.CallbackQuery):
    ref_link = get_referral_link(call.from_user.id)
    invited_cnt = get_invited_count(call.from_user.id)
    text = (
        "⭐️ <b>Партнёрская программа и доступ к чатам приглашённых</b>\n\n"
        f"Ваша личная ссылка:\n<code>{html.escape(ref_link)}</code>\n\n"
        f"Приглашено пользователей: <b>{invited_cnt}</b>\n"
        f"За каждого пользователя, купившего подписку, вы получаете <b>{PARTNER_SHARE_PERCENT}%</b> звёзд от стоимости покупки, "
        "а также можете открывать чаты и сообщения приглашённых в разделе «Мои приглашённые и чаты»."
    )
    await call.message.answer(text, reply_markup=delete_back_kb(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "guide")
async def cb_guide(call: types.CallbackQuery):
    text = (
        "📖 <b>Инструкция:</b>\n\n"
        "1. Активируйте пробный период или оплатите подписку в Telegram Stars ⭐️.\n"
        "2. Скопируйте название бота @Veylt_bot\n"
        "3. Зайдите в профиль-изменить-автоматизация чатов-в поле встваьте название бота и нажмите добавить"
    )
    await show_menu_screen(call, text, reply_markup=back_kb())
    await call.answer()


@dp.callback_query(F.data == "activate_trial")
async def cb_activate_trial(call: types.CallbackQuery):
    user_id = call.from_user.id
    _, trial_used = get_subscription_info(user_id)
    if trial_used:
        await call.answer("Пробный период уже был использован.", show_alert=True)
        return

    new_exp = extend_subscription(user_id, TRIAL_DAYS, mark_trial=True)
    await show_menu_screen(
        call,
        f"✅ <b>Пробный период на {TRIAL_DAYS} дня активирован!</b>\n"
        f"⏳ Активен до: <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>",
        reply_markup=main_menu_kb(user_id),
    )
    await call.answer()


@dp.callback_query(F.data == "my_sub")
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
    await show_menu_screen(call, status_text, reply_markup=back_kb())
    await call.answer()


@dp.callback_query(F.data == "tariffs")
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
    await show_menu_screen(call, text, reply_markup=tariffs_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("buy_"))
async def cb_buy_tariff(call: types.CallbackQuery):
    tariff_key = call.data.replace("buy_", "", 1)
    tariffs = get_tariffs()
    tariff = tariffs.get(tariff_key)
    if not tariff:
        await call.answer("Тариф не найден.", show_alert=True)
        return

    price_stars = int(tariff["price_stars"])
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"Подписка «{tariff['title']}»",
        description=f"Доступ к функциям @Veylt_bot на {tariff['days']} дн.",
        payload=f"tariff:{tariff_key}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=tariff["title"], amount=price_stars)],
    )
    await call.answer()


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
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
        reply_markup=main_menu_kb(user_id),
        parse_mode="HTML",
    )


# --- ЗАПУСК НА СЕРВЕРЕ ---
async def main():
    global bot_username
    me = await bot.get_me()
    bot_username = me.username or ""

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
