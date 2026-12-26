import time
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, Message

from config import Config
from database import db

_COOLDOWNS: dict[int, float] = {}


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
