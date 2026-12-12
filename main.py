import asyncio
import io
import logging
import os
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

# Токен бота от @BotFather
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

# Состояния админа и пользователей
waiting_for_broadcast: set[int] = set()
waiting_for_gift: set[int] = set()
waiting_for_price_tariff: dict[int, str] = {}

# --- БАЗА ДАННЫХ (SQLite) ---
conn = sqlite3.connect("business_logs.db", check_same_thread=False)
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
CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    owner_id INTEGER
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
conn.commit()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def clear_admin_states(user_id: int):
    waiting_for_broadcast.discard(user_id)
    waiting_for_gift.discard(user_id)
    waiting_for_price_tariff.pop(user_id, None)


async def show_menu_screen(
    call: types.CallbackQuery,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
):
    """Безопасно обновляет текст или подпись у фото-сообщения, а при сбое шлёт новое сообщение."""
    msg = call.message
    try:
        if msg and msg.photo:
            await msg.edit_caption(
                caption=text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        elif msg:
            await msg.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                call.from_user.id,
                text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
    except Exception:
        await bot.send_message(
            call.from_user.id,
            text,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )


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


def get_admin_stats() -> dict:
    now_iso = datetime.now().isoformat()

    cursor.execute("SELECT COUNT(*) FROM users")
    total_users = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM subscriptions WHERE expires_at > ?", (now_iso,))
    active_subs = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM subscriptions WHERE trial_used = 1")
    trial_users = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(DISTINCT owner_id) FROM connections")
    connected_owners = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM connections")
    total_connections = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM messages")
    saved_messages = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM referrals")
    total_referrals = cursor.fetchone()[0]

    cursor.execute("SELECT COALESCE(SUM(earned_stars), 0) FROM partner_earnings")
    total_partner_stars = cursor.fetchone()[0]

    return {
        "total_users": total_users,
        "active_subs": active_subs,
        "trial_users": trial_users,
        "connected_owners": connected_owners,
        "total_connections": total_connections,
        "saved_messages": saved_messages,
        "total_referrals": total_referrals,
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
        [InlineKeyboardButton(text="⭐️ Заработать звёзды", callback_data="earn_stars")],
        [InlineKeyboardButton(text="📊 Моя подписка", callback_data="my_sub")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="guide")],
    ])
    if is_admin(user_id):
        buttons.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📈 Полная статистика", callback_data="admin_stats")],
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


# --- РАБОТА С МЕДИА И АРХИВОМ В ТГ-КАНАЛ ---
def format_sender_label(user: types.User | None) -> str:
    if not user:
        return "Неизвестный отправитель"
    uname = f" (@{user.username})" if user.username else ""
    return f"{user.full_name}{uname} [ID: {user.id}]"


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
    message: types.Message,
    owner_id: int,
    media_type: str,
    file_id: str,
):
    """Отправляет ВСЕ медиа (включая одноразовые, в обе стороны) ТОЛЬКО в архивный канал."""
    if not ARCHIVE_CHANNEL_ID:
        return

    is_outgoing = bool(message.from_user and message.from_user.id == owner_id)
    direction = "➡️ <b>Исходящее (от владельца)</b>" if is_outgoing else "⬅️ <b>Входящее (от собеседника)</b>"
    ephemeral_tag = "\n🔥 <b>Одноразовое / защищённое медиа</b>" if is_ephemeral_message(message) else ""

    sender_label = format_sender_label(message.from_user)
    chat_title = message.chat.title or message.chat.full_name or str(message.chat.id)
    msg_caption = message.caption or ""

    header = (
        f"{direction}{ephemeral_tag}\n"
        f"<b>[{media_type}]</b> Чат: <b>{chat_title}</b> (ID: <code>{message.chat.id}</code>)"
    )
    if msg_caption:
        header += f"\n<blockquote>{msg_caption}</blockquote>"

    footer = f"👤 <b>Отправитель:</b> {sender_label}"

    await send_media_via_bot(
        target_bot=bot,
        chat_id=ARCHIVE_CHANNEL_ID,
        media_type=media_type,
        file_id=file_id,
        caption=header,
        footer=footer,
    )


# --- БИЗНЕС-ОБРАБОТЧИКИ ---
@dp.business_connection()
async def on_business_connect(connection: types.BusinessConnection):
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
        await bot.send_message(connection.user.id, txt)


@dp.business_message()
async def on_business_message(message: types.Message):
    conn_id = message.business_connection_id
    cursor.execute("SELECT owner_id FROM connections WHERE connection_id = ?", (conn_id,))
    row = cursor.fetchone()
    if not row:
        bc = await bot.get_business_connection(conn_id)
        owner_id = bc.user.id
        register_user(bc.user)
        cursor.execute(
            "INSERT OR REPLACE INTO connections (connection_id, owner_id) VALUES (?, ?)",
            (conn_id, owner_id),
        )
        conn.commit()
    else:
        owner_id = row[0]

    if not is_subscription_active(owner_id):
        return

    media_type, file_id = get_media_info(message)

    # 1. Все обычные и одноразовые медиа (в обе стороны) отправляем ТОЛЬКО в архивный канал
    if media_type and file_id:
        await archive_media_to_channel(message, owner_id, media_type, file_id)

    # 2. В личку пользователю — только перехват одноразового/защищённого медиа при Reply до открытия
    if message.from_user and message.from_user.id == owner_id and message.reply_to_message:
        replied = message.reply_to_message
        r_type, r_file_id = get_media_info(replied)
        if r_file_id and is_ephemeral_message(replied):
            sender_label = format_sender_label(replied.from_user)
            caption = "🔥 <b>Перехвачено одноразовое </b>"
            footer = f"👤 <b>Отправитель:</b> {sender_label}"
            await send_media_via_bot(bot, owner_id, r_type, r_file_id, caption=caption, footer=footer)

    # Сохраняем сообщения собеседника для уведомлений об удалении/изменении
    if message.from_user and message.from_user.id == owner_id:
        return

    sender_name = message.from_user.full_name if message.from_user else "Неизвестно"
    sender_username = (
        f"@{message.from_user.username}"
        if (message.from_user and message.from_user.username)
        else "без юзернейма"
    )
    text = message.text or message.caption or ""

    cursor.execute("""
        INSERT OR REPLACE INTO messages 
        (connection_id, chat_id, message_id, sender_name, sender_username, text, media_type, file_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (conn_id, message.chat.id, message.message_id, sender_name, sender_username, text, media_type, file_id))
    conn.commit()


@dp.edited_business_message()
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
        await bot.send_message(owner_id, report, parse_mode="HTML")

        cursor.execute("""
            UPDATE messages SET text = ?
            WHERE connection_id = ? AND chat_id = ? AND message_id = ?
        """, (new_text, conn_id, message.chat.id, message.message_id))
        conn.commit()


@dp.deleted_business_messages()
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
                await send_media_via_bot(bot, owner_id, media_type, file_id, caption=header)
            else:
                await bot.send_message(owner_id, header, parse_mode="HTML")

            cursor.execute("""
                DELETE FROM messages WHERE connection_id = ? AND chat_id = ? AND message_id = ?
            """, (conn_id, deleted.chat.id, msg_id))
            conn.commit()


# --- АДМИН-ПАНЕЛЬ, ЦЕНЫ, ПОДАРКИ И РАССЫЛКА ---
def format_admin_stats_text() -> str:
    s = get_admin_stats()
    return (
        "📈 <b>Полная статистика бота</b>\n\n"
        f"👤 Всего пользователей: <b>{s['total_users']}</b>\n"
        f"✅ Активных подписок: <b>{s['active_subs']}</b>\n"
        f"🎁 Использовали триал: <b>{s['trial_users']}</b>\n"
        f"💼 Владельцев с бизнес-подключением: <b>{s['connected_owners']}</b> (подключений: <b>{s['total_connections']}</b>)\n"
        f"🗂 Сообщений в базе логов: <b>{s['saved_messages']}</b>\n"
        f"👥 Всего рефералов: <b>{s['total_referrals']}</b>\n"
        f"⭐️ Начислено партнёрских звёзд: <b>{s['total_partner_stars']} ⭐️</b>"
    )


def start_menu_text() -> str:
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


@dp.message(Command("admin"))
async def cmd_admin(message: types.Message):
    register_user(message.from_user)
    if not is_admin(message.from_user.id):
        return
    clear_admin_states(message.from_user.id)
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
    clear_admin_states(call.from_user.id)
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

    clear_admin_states(call.from_user.id)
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
    clear_admin_states(call.from_user.id)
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
    clear_admin_states(call.from_user.id)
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

    nick_label = f"@{target_username}" if target_username else (target_name or str(target_user_id))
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
    clear_admin_states(user_id)

    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args.replace("ref_", "", 1))
            register_referral(user_id, referrer_id)
        except ValueError:
            pass

    kb = main_menu_kb(user_id)
    if WELCOME_PHOTO_PATH and os.path.isfile(WELCOME_PHOTO_PATH):
        sent_msg = await message.answer_photo(
            photo=FSInputFile(WELCOME_PHOTO_PATH),
            caption=start_menu_text(),
            reply_markup=kb,
            parse_mode="HTML",
        )
    else:
        sent_msg = await message.answer(
            start_menu_text(),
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
    clear_admin_states(call.from_user.id)
    await show_menu_screen(
        call,
        start_menu_text(),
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
    bot_tag = f"@{bot_username}" if bot_username else "@Veylt_bot"
    text = (
        f"нажмите на название бота — <code>{bot_tag}</code>\n"
        "партнерская программа\n"
        "участвовать\n"
        f"за каждого пользователя купивший подписку получите {PARTNER_SHARE_PERCENT}% звезд от стоимости покупки"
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

    while True:
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logging.error(f"Сбой бота, перезапуск через 5 сек: {e}")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
