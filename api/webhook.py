"""Raqam -> Telegram kontakt bot (Vercel + webhook + Postgres).

Operator mijoz raqamini yozadi, bot uni kontakt kartochkasi va
"Yozish" tugmasi (t.me/+raqam havolasi) qilib qaytaradi.

Telegram har bir xabarni POST /api/webhook manziliga yuboradi.
"""

import logging
import os
import re
from urllib.parse import quote

import psycopg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from fastapi import FastAPI, Header, HTTPException, Request

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# setWebhook'dagi secret_token bilan bir xil bo'lishi kerak.
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL", "")
# Mijozga yoziladigan tayyor matn (ixtiyoriy). Bo'sh bo'lsa, chat matnsiz ochiladi.
GREETING_TEXT = os.environ.get("GREETING_TEXT", "")
# Kod yozilmagan 9 xonali raqamlarga qo'shiladigan davlat kodi.
DEFAULT_COUNTRY_CODE = os.environ.get("DEFAULT_COUNTRY_CODE", "998")

SCHEMA = """
CREATE TABLE IF NOT EXISTS operators (
    user_id BIGINT PRIMARY KEY,
    phone TEXT NOT NULL,
    full_name TEXT,
    username TEXT,
    created_at TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE IF NOT EXISTS lookups (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    phone TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT now()
);
"""

dp = Dispatcher()
app = FastAPI()
_schema_ready = False

PHONE_CANDIDATE = re.compile(r"\+?\d[\d\s\-()]{7,}\d")


def normalize_phone(raw: str) -> str | None:
    """Raqamni xalqaro formatga keltiradi (plyussiz). Noto'g'ri bo'lsa None."""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 9:
        digits = DEFAULT_COUNTRY_CODE + digits
    if 10 <= len(digits) <= 15:
        return digits
    return None


def extract_phones(text: str) -> list[str]:
    """Matndan barcha raqamlarni ajratib oladi (takrorlarsiz, tartib saqlanadi)."""
    phones: list[str] = []
    for match in PHONE_CANDIDATE.findall(text):
        phone = normalize_phone(match)
        if phone and phone not in phones:
            phones.append(phone)
    return phones


def chat_link(phone: str) -> str:
    link = f"https://t.me/+{phone}"
    if GREETING_TEXT:
        link += f"?text={quote(GREETING_TEXT)}"
    return link


async def is_registered(db: psycopg.AsyncConnection, user_id: int) -> bool:
    cur = await db.execute("SELECT 1 FROM operators WHERE user_id = %s", (user_id,))
    return await cur.fetchone() is not None


SHARE_KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Raqamni ulashish", request_contact=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


@dp.message(CommandStart())
async def start(message: Message, db: psycopg.AsyncConnection) -> None:
    if await is_registered(db, message.from_user.id):
        await message.answer(
            "Mijoz raqamini yuboring — kontakt qilib qaytaraman.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    await message.answer(
        "👋 Xush kelibsiz!\n\n"
        "Mijoz raqamini yozasiz — biz uni Telegram <b>kontakt</b> qilib qaytaramiz. "
        "Kontaktni bir bosib mijozga darhol yozasiz, uni saqlash shart emas.\n\n"
        "Ro'yxatdan o'tish uchun pastdagi tugma orqali raqamingizni ulashing 👇",
        reply_markup=SHARE_KEYBOARD,
    )


@dp.message(F.contact)
async def register(message: Message, db: psycopg.AsyncConnection) -> None:
    contact = message.contact
    # Faqat o'z raqamini ulashgan bo'lsa qabul qilamiz.
    if contact.user_id != message.from_user.id:
        await message.answer(
            "Iltimos, pastdagi tugma orqali <b>o'z</b> raqamingizni ulashing.",
            reply_markup=SHARE_KEYBOARD,
        )
        return
    await db.execute(
        """
        INSERT INTO operators (user_id, phone, full_name, username)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE
        SET phone = EXCLUDED.phone,
            full_name = EXCLUDED.full_name,
            username = EXCLUDED.username
        """,
        (
            message.from_user.id,
            re.sub(r"\D", "", contact.phone_number),
            message.from_user.full_name,
            message.from_user.username,
        ),
    )
    await message.answer(
        "✅ Ro'yxatdan o'tdingiz!\n\n"
        "Endi mijoz raqamini yuboring, masalan: <code>+998 90 123 45 67</code>\n"
        "Bir xabarda bir nechta raqam yuborsangiz ham bo'ladi.",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(F.text)
async def lookup(message: Message, db: psycopg.AsyncConnection) -> None:
    if not await is_registered(db, message.from_user.id):
        await message.answer(
            "Avval ro'yxatdan o'ting — pastdagi tugma orqali raqamingizni ulashing 👇",
            reply_markup=SHARE_KEYBOARD,
        )
        return

    phones = extract_phones(message.text)
    if not phones:
        await message.answer(
            "Raqam topilmadi. Namuna: <code>+998 90 123 45 67</code> yoki <code>901234567</code>"
        )
        return

    for phone in phones[:20]:
        await db.execute(
            "INSERT INTO lookups (user_id, phone) VALUES (%s, %s)",
            (message.from_user.id, phone),
        )
        await message.answer_contact(
            phone_number=f"+{phone}",
            first_name=f"Mijoz +{phone}",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="✍️ Telegramda yozish", url=chat_link(phone))]
                ]
            ),
        )


def make_bot() -> Bot:
    return Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))


async def process_update(data: dict) -> None:
    global _schema_ready
    bot = make_bot()
    try:
        # prepare_threshold=None: Neon'ning pooled (pgbouncer) ulanishi bilan mos.
        async with await psycopg.AsyncConnection.connect(
            DATABASE_URL, autocommit=True, prepare_threshold=None
        ) as db:
            if not _schema_ready:
                await db.execute(SCHEMA)
                _schema_ready = True
            update = Update.model_validate(data, context={"bot": bot})
            await dp.feed_update(bot, update, db=db)
    finally:
        await bot.session.close()


@app.get("/{path:path}")
async def health(path: str) -> dict:
    return {
        "ok": True,
        "bot_token": bool(BOT_TOKEN),
        "webhook_secret": bool(WEBHOOK_SECRET),
        "database": bool(DATABASE_URL),
    }


@app.post("/{path:path}")
async def webhook(
    path: str,
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict:
    if not WEBHOOK_SECRET or x_telegram_bot_api_secret_token != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="forbidden")
    try:
        await process_update(await request.json())
    except Exception:
        # Xato bo'lsa ham 200 qaytaramiz, aks holda Telegram shu xabarni qayta-qayta yuboradi.
        logging.exception("update ishlov berishda xato")
    return {"ok": True}
