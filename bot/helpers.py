import html
import time
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, Message

from config import Config
from database import db

_COOLDOWNS: dict[int, float] = {}


def esc(text: str) -> str:
    """Safely escape user or AI text before inserting into HTML messages."""
    return html.escape(str(text or ""))


def is_owner(user_id: int) -> bool:
    return user_id == Config.OWNER_ID


def check_cooldown(user_id: int) -> float:
    if is_owner(user_id):
        return 0.0
    now = time.monotonic()
    last = _COOLDOWNS.get(user_id, 0.0)
    rem = Config.COOLDOWN_SECONDS - (now - last)
    if rem > 0:
        return rem
    _COOLDOWNS[user_id] = now
    return 0.0


def format_countdown(reset_iso: str) -> str:
    now = datetime.now(timezone.utc)
    target = datetime.fromisoformat(reset_iso)
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    diff = target - now
    if diff.total_seconds() <= 0:
        return "Resetting now"
    days = diff.days
    hours = diff.seconds // 3600
    mins = (diff.seconds % 3600) // 60
    return f"{days}d {hours}h {mins}m"


def split_long_text(text: str, limit: int = 3900) -> list[str]:
    """Splits long AI replies cleanly on paragraph/line boundaries without cutting mid-word."""
    text = (text or "").strip()
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    return chunks


async def send_long_text(
    message: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    chunks = split_long_text(text)
    for i, chunk in enumerate(chunks):
        kb = reply_markup if i == len(chunks) - 1 else None
        await message.answer(chunk, reply_markup=kb)


async def edit_or_send_long(
    status_msg: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    chunks = split_long_text(text)
    first_kb = reply_markup if len(chunks) == 1 else None
    await status_msg.edit_text(chunks[0], reply_markup=first_kb)
    for i, chunk in enumerate(chunks[1:], start=1):
        kb = reply_markup if i == len(chunks) - 1 else None
        await status_msg.answer(chunk, reply_markup=kb)


async def send_log(bot: Bot, text: str) -> None:
    if not Config.LOG_CHAT_ID:
        return
    try:
        await bot.send_message(Config.LOG_CHAT_ID, text, parse_mode="HTML")
    except Exception:
        pass


async def send_with_custom_media(
    message: Message,
    media_key: str,
    caption: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Sends a photo/animation if Owner configured one via /set*pic, else plain text."""
    media = await db.get_setting(media_key)
    if isinstance(media, dict) and media.get("file_id"):
        try:
            if media.get("type") == "animation":
                await message.answer_animation(
                    media["file_id"],
                    caption=caption,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return
            await message.answer_photo(
                media["file_id"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            return
        except Exception:
            pass
    await message.answer(caption, parse_mode="HTML", reply_markup=reply_markup)
