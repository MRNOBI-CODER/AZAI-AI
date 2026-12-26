import html
import re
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


def md_to_telegram_html(text: str) -> str:
    """
    Converts common AI Markdown (**bold**, ### headings, `code`, ```blocks```, tables, ---)
    into clean, safe Telegram HTML so raw ** and ### never show up in chat.
    """
    if not text:
        return ""

    # 1. Extract fenced code blocks first so their contents stay untouched
    code_blocks: list[str] = []

    def _save_code_block(m: re.Match) -> str:
        body = html.escape(m.group(2).strip("\n"))
        idx = len(code_blocks)
        code_blocks.append(f"<pre>{body}</pre>")
        return f"@@CODEBLOCK{idx}@@"

    s = re.sub(r"```([a-zA-Z0-9_+-]*)\n?(.*?)```", _save_code_block, text, flags=re.DOTALL)

    # 2. Extract inline code spans
    inline_codes: list[str] = []

    def _save_inline(m: re.Match) -> str:
        body = html.escape(m.group(1))
        idx = len(inline_codes)
        inline_codes.append(f"<code>{body}</code>")
        return f"@@INLINECODE{idx}@@"

    s = re.sub(r"`([^`\n]+)`", _save_inline, s)

    # 3. Clean up horizontal rules & Markdown pipe tables line-by-line
    cleaned_lines: list[str] = []
    for line in s.splitlines():
        stripped = line.strip()
        # Drop raw --- / *** / === horizontal rules and table separator rows |---|---|
        if re.fullmatch(r"[-*_]{3,}", stripped):
            continue
        if re.fullmatch(r"\|?[\s:-]+\|[\s|:-]+", stripped):
            continue
        # Convert Markdown table row | A | B | -> • A — B
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            cells = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            if cells:
                cleaned_lines.append("• " + " — ".join(cells))
            continue
        # Convert ### Heading -> **Heading**
        hm = re.match(r"^#{1,6}\s+(.+)$", stripped)
        if hm:
            cleaned_lines.append(f"**{hm.group(1).strip()}**")
            continue
        cleaned_lines.append(line)

    s = "\n".join(cleaned_lines)
    # Remove excessive blank lines
    s = re.sub(r"\n{3,}", "\n\n", s)

    # 4. Escape raw HTML entities
    s = html.escape(s)

    # 5. Convert Markdown links [Label](https://...) -> <a href="...">Label</a>
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
        r'<a href="\2">\1</a>',
        s,
    )

    # 6. Bold **text** and __text__
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s, flags=re.DOTALL)
    s = re.sub(r"__(.+?)__", r"<b>\1</b>", s, flags=re.DOTALL)

    # 7. Restore code spans & code blocks
    for idx, val in enumerate(inline_codes):
        s = s.replace(f"@@INLINECODE{idx}@@", val)
    for idx, val in enumerate(code_blocks):
        s = s.replace(f"@@CODEBLOCK{idx}@@", val)

    return s.strip()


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


def split_long_text(text: str, limit: int = 3800) -> list[str]:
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
    in_group = message.chat.type in ("group", "supergroup")
    for i, chunk in enumerate(chunks):
        kb = reply_markup if i == len(chunks) - 1 else None
        send_fn = message.reply if (in_group and i == 0) else message.answer
        try:
            await send_fn(
                md_to_telegram_html(chunk),
                parse_mode="HTML",
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception:
            await send_fn(chunk, reply_markup=kb, disable_web_page_preview=True)


async def edit_or_send_long(
    status_msg: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    chunks = split_long_text(text)
    first_kb = reply_markup if len(chunks) == 1 else None
    try:
        await status_msg.edit_text(
            md_to_telegram_html(chunks[0]),
            parse_mode="HTML",
            reply_markup=first_kb,
            disable_web_page_preview=True,
        )
    except Exception:
        await status_msg.edit_text(chunks[0], reply_markup=first_kb, disable_web_page_preview=True)
    for i, chunk in enumerate(chunks[1:], start=1):
        kb = reply_markup if i == len(chunks) - 1 else None
        try:
            await status_msg.answer(
                md_to_telegram_html(chunk),
                parse_mode="HTML",
                reply_markup=kb,
                disable_web_page_preview=True,
            )
        except Exception:
            await status_msg.answer(chunk, reply_markup=kb, disable_web_page_preview=True)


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
