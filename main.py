import asyncio
import io
import logging
import os
import sqlite3
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    PreCheckoutQuery,
)
from dotenv import load_dotenv

load_dotenv()

# Токен бота от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "9006180139:AAFAt55t4NjD2Kjzx0NeX47bkHWM9KFIH2A").strip()
if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в .env или переменных окружения")

# ID отдельного ТГ-канала для архива всех медиа (бот должен быть админом с правом публикации)
raw_channel_id = os.getenv("ARCHIVE_CHANNEL_ID", "-1005930391059").strip()
ARCHIVE_CHANNEL_ID: int | None = int(raw_channel_id) if raw_channel_id else None

# Настройки триала, тарифов (в Stars) и рефералки
TRIAL_DAYS = 3
TARIFFS = {
    "7": {"days": 7, "stars": 50, "title": "7 дней"},
    "30": {"days": 30, "stars": 100, "title": "30 дней"},
    "90": {"days": 90, "stars": 250, "title": "90 дней"},
}
REF_REQUIRED_30D_BUYERS = 3
REF_REWARD_DAYS = 14

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
bot_username = ""

# --- БАЗА ДАННЫХ (SQLite) ---
conn = sqlite3.connect("business_logs.db", check_same_thread=False)
cursor = conn.cursor()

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
    referrer_id INTEGER,
    counted_30d INTEGER DEFAULT 0
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS referral_progress (
    referrer_id INTEGER PRIMARY KEY,
    qualified_count INTEGER DEFAULT 0,
    total_rewarded_batches INTEGER DEFAULT 0
)
""")
conn.commit()


# --- ПОДПИСКИ И РЕФЕРАЛЫ ---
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
        "INSERT INTO referrals (invited_id, referrer_id, counted_30d) VALUES (?, ?, 0)",
        (invited_id, referrer_id),
    )
    cursor.execute("""
        INSERT OR IGNORE INTO referral_progress (referrer_id, qualified_count, total_rewarded_batches)
        VALUES (?, 0, 0)
    """, (referrer_id,))
    conn.commit()


async def process_referral_reward_on_30d_purchase(buyer_id: int):
    cursor.execute("SELECT referrer_id, counted_30d FROM referrals WHERE invited_id = ?", (buyer_id,))
    ref_row = cursor.fetchone()
    if not ref_row:
        return

    referrer_id, counted_30d = ref_row
    if counted_30d:
        return

    cursor.execute("UPDATE referrals SET counted_30d = 1 WHERE invited_id = ?", (buyer_id,))
    cursor.execute("""
        INSERT OR IGNORE INTO referral_progress (referrer_id, qualified_count, total_rewarded_batches)
        VALUES (?, 0, 0)
    """, (referrer_id,))
    cursor.execute(
        "SELECT qualified_count, total_rewarded_batches FROM referral_progress WHERE referrer_id = ?",
        (referrer_id,),
    )
    qual_count, batches = cursor.fetchone()
    qual_count += 1

    if qual_count >= REF_REQUIRED_30D_BUYERS:
        qual_count = 0
        batches += 1
        new_exp = extend_subscription(referrer_id, REF_REWARD_DAYS)
        cursor.execute("""
            UPDATE referral_progress
            SET qualified_count = ?, total_rewarded_batches = ?
            WHERE referrer_id = ?
        """, (qual_count, batches, referrer_id))
        conn.commit()

        try:
            await bot.send_message(
                referrer_id,
                f"🎉 <b>Реферальный бонус начислен!</b>\n"
                f"3 ваших реферала купили подписку на 30 дней.\n"
                f"Вам добавлено <b>+{REF_REWARD_DAYS} дней</b> бесплатно!\n"
                f"⏳ Подписка активна до: <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>",
                parse_mode="HTML",
            )
        except Exception as e:
            logging.warning(f"Не удалось отправить бонус рефереру {referrer_id}: {e}")
    else:
        cursor.execute("""
            UPDATE referral_progress
            SET qualified_count = ?
            WHERE referrer_id = ?
        """, (qual_count, referrer_id))
        conn.commit()


def get_referral_stats(user_id: int):
    cursor.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (user_id,))
    invited_total = cursor.fetchone()[0]

    cursor.execute(
        "SELECT qualified_count, total_rewarded_batches FROM referral_progress WHERE referrer_id = ?",
        (user_id,),
    )
    prog = cursor.fetchone()
    qual_count = prog[0] if prog else 0
    batches = prog[1] if prog else 0
    return invited_total, qual_count, batches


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
        [InlineKeyboardButton(text="👥 Реферальная система", callback_data="referrals")],
        [InlineKeyboardButton(text="📊 Моя подписка", callback_data="my_sub")],
        [InlineKeyboardButton(text="📖 Инструкция", callback_data="guide")],
    ])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def tariffs_kb() -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton(
                text=f"⭐️ {info['title']} — {info['stars']} Stars",
                callback_data=f"buy_{key}",
            )
        ]
        for key, info in TARIFFS.items()
    ]
    buttons.append([InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад в меню", callback_data="back_main")]]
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
    """Отправляет ВСЕ медиа (включая одноразовые, в обе стороны) в архивный канал."""
    if not ARCHIVE_CHANNEL_ID:
        return

    is_outgoing = bool(message.from_user and message.from_user.id == owner_id)
    direction = "➡️ <b>Исходящее (от владельца)</b>" if is_outgoing else "⬅️ <b>Входящее (от собеседника)</b>"

    is_ephemeral = bool(
        getattr(message, "has_protected_content", False)
        or getattr(message, "has_media_spoiler", False)
        or (message.photo and getattr(message.photo[-1], "ttl_seconds", None))
        or (message.video and getattr(message.video, "ttl_seconds", None))
    )
    ephemeral_tag = "\n🔥 <b>Одноразовое / защищённое медиа</b>" if is_ephemeral else ""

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

    # 1. Отправляем в ТГК ВСЕ медиа (включая одноразовые): и от владельца, и от собеседника
    if media_type and file_id:
        await archive_media_to_channel(message, owner_id, media_type, file_id)

    # 2. Перехват медиа через ответ (Reply) до открытия
    if message.from_user and message.from_user.id == owner_id and message.reply_to_message:
        replied = message.reply_to_message
        r_type, r_file_id = get_media_info(replied)
        if r_file_id and (
            replied.has_protected_content
            or replied.has_media_spoiler
            or r_type in ["photo", "video", "video_note", "voice", "animation", "audio", "document", "sticker"]
        ):
            sender_label = format_sender_label(replied.from_user)
            caption = "🔥 <b>Перехвачено медиа при ответе (Reply)</b>"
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


# --- ОБРАБОТЧИКИ МЕНЮ, ОПЛАТЫ И РЕФЕРАЛОВ ---
@dp.message(CommandStart())
async def cmd_start(message: types.Message, command: CommandObject):
    user_id = message.from_user.id

    if command.args and command.args.startswith("ref_"):
        try:
            referrer_id = int(command.args.replace("ref_", "", 1))
            register_referral(user_id, referrer_id)
        except ValueError:
            pass

    text = (
        "👋 <b>Бизнес-ассистент для Telegram</b>\n\n"
        "• 🗑 Отслеживание <b>удалённых</b> сообщений и медиа\n"
        "• ✏️ История <b>изменённых</b> сообщений (Было → Стало)\n"
        "• 🔥 Чтобы сохранить одноразовое сообщение — ответьте на него до открытия\n"
        f"• 👥 За каждых <b>{REF_REQUIRED_30D_BUYERS} рефералов</b>, купивших подписку на 30 дней — <b>+{REF_REWARD_DAYS} дней</b> бесплатно!\n\n"
        "Выберите действие:"
    )
    await message.answer(text, reply_markup=main_menu_kb(user_id), parse_mode="HTML")

@dp.callback_query(F.data == "back_main")
async def cb_back_main(call: types.CallbackQuery):
    await call.message.edit_text(
        "🏠 <b>Главное меню</b>",
        reply_markup=main_menu_kb(call.from_user.id),
        parse_mode="HTML",
    )
    await call.answer()


@dp.callback_query(F.data == "referrals")
async def cb_referrals(call: types.CallbackQuery):
    user_id = call.from_user.id
    ref_link = (
        f"https://t.me/{bot_username}?start=ref_{user_id}"
        if bot_username
        else f"ref_{user_id}"
    )
    invited_total, qual_count, batches = get_referral_stats(user_id)

    text = (
        "👥 <b>Реферальная система</b>\n\n"
        f"Пригласите <b>{REF_REQUIRED_30D_BUYERS} человек</b>, которые купят подписку на <b>30 дней</b>, "
        f"и получите <b>+{REF_REWARD_DAYS} дней</b> подписки бесплатно!\n\n"
        f"🔗 Ваша ссылка:\n<code>{ref_link}</code>\n\n"
        f"📊 <b>Ваша статистика:</b>\n"
        f"• Всего перешло по ссылке: <b>{invited_total}</b>\n"
        f"• Купили 30 дней (текущий круг): <b>{qual_count} / {REF_REQUIRED_30D_BUYERS}</b>\n"
        f"• Выдано бонусов по +14 дней: <b>{batches}</b>"
    )
    await call.message.edit_text(text, reply_markup=back_kb(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "guide")
async def cb_guide(call: types.CallbackQuery):
    text = (
        "📖 <b>Инструкция:</b>\n\n"
        "1. Активируйте пробный период или оплатите подписку в Stars.\n"
        "2. Скопируйте название бота @Veylt_bot\n"
        "3. Зайдите в профиль-изменить-автоматизация чатов-в поле встваьте название бота и нажмите добавить"
    )
    await call.message.edit_text(text, reply_markup=back_kb(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "activate_trial")
async def cb_activate_trial(call: types.CallbackQuery):
    user_id = call.from_user.id
    _, trial_used = get_subscription_info(user_id)
    if trial_used:
        await call.answer("Пробный период уже был использован.", show_alert=True)
        return

    new_exp = extend_subscription(user_id, TRIAL_DAYS, mark_trial=True)
    await call.message.edit_text(
        f"✅ <b>Пробный период на {TRIAL_DAYS} дня активирован!</b>\n"
        f"⏳ Активен до: <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>",
        reply_markup=main_menu_kb(user_id),
        parse_mode="HTML",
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
    await call.message.edit_text(status_text, reply_markup=back_kb(), parse_mode="HTML")
    await call.answer()


@dp.callback_query(F.data == "tariffs")
async def cb_tariffs(call: types.CallbackQuery):
    await call.message.edit_text(
        "⭐️ <b>Выберите тариф (оплата в Telegram Stars):</b>",
        reply_markup=tariffs_kb(),
        parse_mode="HTML",
    )
    await call.answer()


@dp.callback_query(F.data.startswith("buy_"))
async def cb_buy_tariff(call: types.CallbackQuery):
    tariff_key = call.data.replace("buy_", "")
    tariff = TARIFFS.get(tariff_key)
    if not tariff:
        await call.answer("Тариф не найден.", show_alert=True)
        return

    prices = [LabeledPrice(label=f"Подписка на {tariff['title']}", amount=tariff["stars"])]

    # Первая кнопка обязательно pay=True, второй ряд — кнопка "Назад" внутри самой карточки счёта
    invoice_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Заплатить ⭐️ {tariff['stars']}", pay=True)],
            [InlineKeyboardButton(text="◀️ Назад", callback_data="cancel_invoice")],
        ]
    )

    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"Подписка на {tariff['title']}",
        description=f"Доступ ко всем функциям бизнес-ассистента на {tariff['days']} дней.",
        payload=f"sub_{tariff['days']}",
        provider_token="",
        currency="XTR",
        prices=prices,
        reply_markup=invoice_kb,
    )
    await call.answer()


@dp.callback_query(F.data == "cancel_invoice")
async def cb_cancel_invoice(call: types.CallbackQuery):
    try:
        await call.message.delete()
    except Exception:
        pass
    await call.answer()


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@dp.message(F.successful_payment)
async def on_successful_payment(message: types.Message):
    payload = message.successful_payment.invoice_payload
    if payload.startswith("sub_"):
        days = int(payload.replace("sub_", ""))
        buyer_id = message.from_user.id
        new_exp = extend_subscription(buyer_id, days)

        if days == 30:
            await process_referral_reward_on_30d_purchase(buyer_id)

        await message.answer(
            f"🎉 <b>Оплата прошла успешно!</b>\n"
            f"Подписка продлена на <b>{days} дн.</b>\n"
            f"⏳ Активна до: <b>{new_exp.strftime('%d.%m.%Y %H:%M')}</b>",
            reply_markup=main_menu_kb(buyer_id),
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
