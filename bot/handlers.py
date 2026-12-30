import asyncio
import io
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)

from bot.helpers import (
    check_cooldown,
    edit_or_send_long,
    esc,
    format_countdown,
    is_owner,
    send_log,
    send_long_text,
    send_with_custom_media,
)
from config import Config
from database import db, utcnow
from services.ai_router import AIUnavailableError, detect_natural_intent, generate_reply, generate_reply_stream, transcribe_voice, _safe_err
from services.studio import (
    generate_pdf_doc,
    generate_pptx_deck,
    generate_tts_mp3,
    generate_website_html,
    xray_website,
)
from services.payments import generate_upi_qr
from services.tools import (
    LOCAL_TZ,
    analyze_github_repo,
    analyze_youtube,
    build_project_zip,
    download_social_media,
    edit_image_flux2,
    generate_image,
    get_reel_stream_info,
    search_reels_nologin,
    parse_reminder_time,
    extract_document_text,
    run_diagnostics,
    web_search_and_links,
)
from services.verification import generate_otp, is_valid_email, send_otp_email
from ui.fonts import BRAND, DIV, stylize

router = Router()


class StyledButton(InlineKeyboardButton):
    """Telegram Bot API 9.4 colored inline button ('primary'=Blue, 'success'=Green, 'danger'=Red)."""
    style: Optional[str] = None
_BOT_ME_CACHE = None
_REELS_QUEUE: dict[int, dict] = {}
_LAST_PHOTO_CTX: dict[int, dict] = {}


def _img_style_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                StyledButton(text=f"🎌 {stylize('Anime')}", callback_data="img_restyle:anime", style="primary"),
                StyledButton(text=f"🌃 {stylize('Cyberpunk')}", callback_data="img_restyle:cyberpunk", style="primary"),
            ],
            [
                StyledButton(text=f"✨ {stylize('Ghibli')}", callback_data="img_restyle:ghibli", style="success"),
                StyledButton(text=f"🔄 {stylize('Regenerate')}", callback_data="img_regen", style="success"),
            ],
        ]
    )


def _auto_extract_memory(text: str) -> Optional[str]:
    """Silently detects enduring user facts ('mera naam X hai', 'yaad rakhna ...', 'remember that ...')."""
    import re as _re
    t = (text or "").strip()
    if len(t) < 8 or len(t) > 180 or t.endswith("?"):
        return None
    patterns = [
        r"(?:yaad\s+rakhna|yad\s+rakhna|remember\s+that|note\s+kar\s+le|don'?t\s+forget)\s*[:,-]?\s*(.+)",
        r"\b(mera\s+(?:naam|name|birthday|exam|college|city|gaav|kaam)\s+.{3,90})",
        r"\b(my\s+(?:name|birthday|exam|college|job|goal)\s+is\s+.{2,90})",
        r"\b(main\s+[A-Za-z0-9\s]{2,35}\s+(?:me|mein)\s+rehta\s+h(?:oon|u|ai))",
    ]
    for pat in patterns:
        m = _re.search(pat, t, flags=_re.IGNORECASE)
        if m:
            fact = m.group(1).strip(" .!?,")
            if 5 <= len(fact) <= 140:
                return fact
    return None


async def _get_bot_me(bot: Bot):
    global _BOT_ME_CACHE
    if _BOT_ME_CACHE is None:
        _BOT_ME_CACHE = await bot.get_me()
    return _BOT_ME_CACHE

AWAITING_EMAIL: set[int] = set()
AWAITING_OTP: set[int] = set()
AWAITING_UPI_PROOF: dict[int, str] = {}
PENDING_CONFIRM: dict[int, dict] = {}
PENDING_MEDIA_LINKS: dict[int, str] = {}


# ===========================================================================
# Access & Quota Guard
# ===========================================================================
async def guard_access(message: Message, feature: str) -> Optional[dict]:
    uid = message.from_user.id
    chat_type = message.chat.type

    # Strict GC Gate in handlers already filters out untagged messages; allow tagged/replied GC users through

    user, _ = await db.ensure_user(
        uid, message.from_user.username or "", message.from_user.full_name or ""
    )
    if user.get("is_banned"):
        await message.answer("Your access to AZAI has been restricted by the administrator.")
        return None

    user = await db.check_and_reset_quota(user)

    rem = check_cooldown(uid)
    if rem > 0:
        await message.answer(f"Please wait {rem:.0f}s before sending your next request.")
        return None

    if is_owner(uid) or user.get("is_vip"):
        return user

    if not user.get("verified"):
        if user.get("trial_used", 0) >= Config.TRIAL_MESSAGES:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [StyledButton(text=f"🔐 {stylize('Verify Gmail & Unlock Free Credits')}", callback_data="start_verify", style="success")]
                ]
            )
            await send_with_custom_media(
                message,
                "verify_pic",
                (
                    f"<b>🔐 {stylize('Free Trial Completed')} ({Config.TRIAL_MESSAGES}/{Config.TRIAL_MESSAGES})</b>\n"
                    f"{DIV}\n"
                    f"Verify your email with a quick 6-digit OTP to unlock "
                    f"<b>{await db.get_free_limit()} Free Credits</b> every {Config.RESET_DAYS} days.\n"
                    f"No passwords or Google login required."
                ),
                reply_markup=kb,
            )
            return None
        await db.inc_user(uid, {"trial_used": 1})

    cost = Config.CREDIT_COSTS.get(feature, 15)
    if cost > 0 and user.get("credits", 0) < cost:
        countdown = format_countdown(user["reset_at"])
        me = await message.bot.get_me()
        ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [StyledButton(text=f"⚡ {stylize('Upgrade Plan (Pro / Max)')}", callback_data="open_plans", style="success")],
                [
                    StyledButton(
                        text=f"🎁 {stylize('Refer Friends (+100 Credits)')}",
                        url=f"https://t.me/share/url?url={ref_link}&text=Try%20AZAI%20-%20Next-Gen%20AI%20Assistant!",
                        style="primary",
                    )
                ],
            ]
        )
        await send_with_custom_media(
            message,
            "limit_pic",
            (
                f"<b>⚡ {stylize('Credit Limit Reached')}</b>\n"
                f"{DIV}\n"
                f"This action requires <b>{cost} credits</b>, and you have <b>{user.get('credits', 0)}</b> left.\n"
                f"Next free reset: <b>{countdown}</b>\n\n"
                f"Upgrade your plan for higher limits, or invite friends to earn free credits instantly."
            ),
            reply_markup=kb,
        )
        return None

    return user


async def charge_credits(bot: Bot, user: dict, feature: str, preview: str) -> None:
    uid = user["user_id"]
    cost = Config.CREDIT_COSTS.get(feature, 15)
    if not (is_owner(uid) or user.get("is_vip")):
        inc_fields = {"total_requests": 1}
        if cost > 0:
            inc_fields["credits"] = -cost
        await db.inc_user(uid, inc_fields)
        left = max(0, user.get("credits", 0) - cost)
    else:
        await db.inc_user(uid, {"total_requests": 1})
        left = "Unlimited"

    await send_log(
        bot,
        f"<b>#{feature.upper()}</b> | User: <code>{uid}</code> (@{user.get('username') or 'none'})\n"
        f"Credits Left: <b>{left}</b>\n"
        f"Prompt: <code>{preview[:120]}</code>",
    )


# ===========================================================================
# Viral Group Chat Marketing Handler
# ===========================================================================
@router.my_chat_member()
async def on_added_to_group(event: ChatMemberUpdated, bot: Bot):
    chat = event.chat
    if chat.type not in ("group", "supergroup"):
        return
    if event.new_chat_member.status not in ("member", "administrator"):
        return

    adder = event.from_user
    if is_owner(adder.id):
        await bot.send_message(
            chat.id,
            f"<b>⚡ {BRAND} {stylize('Online')}</b> — Owner mode active in this group.",
            parse_mode="HTML",
        )
        return

    if await db.has_sent_group_promo(chat.id):
        return
    await db.mark_group_promo_sent(chat.id)

    me = await _get_bot_me(bot)
    ref_url = f"https://t.me/{me.username}?start=ref_{adder.id}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [StyledButton(text=f"🚀 {stylize('Try AZAI Free in DM')}", url=ref_url, style="success")]
        ]
    )
    await bot.send_message(
        chat.id,
        (
            f"<b>✨ {stylize('Meet AZAI — Personal AI Agent')}</b>\n"
            f"{DIV}\n"
            f"Smart Chat • HD AI Images • Code & Repo Analysis • Web Search • Reminders\n\n"
            f"<i>AZAI operates privately in DM for your privacy and speed. Tap below to start with bonus credits!</i>"
        ),
        parse_mode="HTML",
        reply_markup=kb,
    )
    await send_log(
        bot,
        f"<b>#GROUP_PROMO</b> | Added to <b>{chat.title}</b> (<code>{chat.id}</code>) "
        f"by <code>{adder.id}</code> (@{adder.username or 'none'})",
    )


# ===========================================================================
# Public User Commands
# ===========================================================================
@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot):
    uid = message.from_user.id
    if message.chat.type != "private" and not is_owner(uid):
        return

    args = message.text.split(maxsplit=1)
    ref_id = None
    if len(args) > 1 and args[1].startswith("ref_"):
        try:
            ref_id = int(args[1].replace("ref_", "").strip())
        except ValueError:
            pass

    user, is_new = await db.ensure_user(
        uid, message.from_user.username or "", message.from_user.full_name or "", referred_by=ref_id
    )
    user = await db.check_and_reset_quota(user)

    if is_new:
        await send_log(
            bot,
            f"<b>#NEW_USER</b>\nName: {message.from_user.full_name}\n"
            f"Username: @{message.from_user.username or 'none'}\n"
            f"ID: <code>{uid}</code>\nReferred By: <code>{ref_id or 'Direct'}</code>",
        )

    if not user.get("preferred_lang"):
        lang_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text=f"🇮🇳 {stylize('Hinglish')}", callback_data="set_lang:hinglish"),
                    InlineKeyboardButton(text=f"🇬🇧 {stylize('English')}", callback_data="set_lang:english"),
                ]
            ]
        )
        await send_with_custom_media(
            message,
            "start_pic",
            (
                f"<b>⚡ {stylize('Welcome to AZAI')}</b>\n"
                f"{DIV}\n"
                f"Quick 1-time setup — choose how you want me to talk with you:"
            ),
            reply_markup=lang_kb,
        )
        return

    await _send_welcome_home(message)


async def _send_welcome_home(message: Message):
    rows = []
    if Config.BASE_URL.startswith("https://"):
        rows.append([
            StyledButton(
                text=f"🚀 {stylize('Open AZAI Studio')}",
                web_app=WebAppInfo(url=f"{Config.BASE_URL}/studio"),
                style="primary",
            )
        ])
    rows.extend([
        [
            StyledButton(text=f"👤 {stylize('Profile & Credits')}", callback_data="open_profile", style="primary"),
            StyledButton(text=f"⚡ {stylize('Upgrade Plan')}", callback_data="open_plans", style="success"),
        ],
        [
            InlineKeyboardButton(text=f"🌐 {stylize('My Sites')}", callback_data="open_mysites"),
            InlineKeyboardButton(text=f"🧠 {stylize('My Memory')}", callback_data="open_memory"),
        ],
        [
            InlineKeyboardButton(text=f"🔗 {stylize('Connected Apps')}", callback_data="open_apps"),
            InlineKeyboardButton(text=f"🎁 {stylize('Refer & Earn')}", callback_data="open_refer"),
        ],
        [
            StyledButton(text=f"📢 {stylize('Updates')}", url=Config.UPDATES_URL, style="primary"),
            StyledButton(text=f"💬 {stylize('Support')}", url=Config.SUPPORT_URL, style="primary"),
        ],
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    caption = (
        f"<b>⚡ {stylize('Welcome to AZAI')} v{Config.APP_VERSION}</b>\n"
        f"{DIV}\n"
        f"Your personal AI Studio for unlimited smart chat, <b>live hosted websites</b> (/site), "
        f"<b>website X-Ray &amp; SEO audit</b> (/xray), <b>PowerPoint &amp; PDF creation</b> (/ppt, /pdf), "
        f"<b>studio voiceovers</b> (/voice), HD images (/img), and Insta/YouTube playback.\n\n"
        f"Just type naturally or drop any link — use /help to view all tools.\n\n"
        f"⚡ {stylize('Powered By')}: <a href=\"{Config.UPDATES_URL}\">{stylize('EGO NETWORKS')}</a>  |  "f"<a href=\"{Config.DEVELOPER_URL}\">{stylize('Developer')}</a>"
    )
    await send_with_custom_media(message, "start_pic", caption, reply_markup=kb)


@router.callback_query(F.data.startswith("set_lang:"))
async def cb_set_lang(cb: CallbackQuery):
    lang = cb.data.split(":", 1)[1]
    await db.update_user(cb.from_user.id, {"preferred_lang": lang})
    await cb.answer(f"Language locked: {lang.title()}!")
    try:
        await cb.message.delete()
    except Exception:
        pass
    await _send_welcome_home(cb.message)


@router.message(Command("help"))
async def cmd_help(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    c = Config.CREDIT_COSTS
    text = (
        f"<b>📘 {BRAND} — {stylize('Features & Credit Guide')}</b>\n"
        f"{DIV}\n"
        f"• <b>Smart Chat:</b> Unlimited Free Chat (after quick OTP verification)\n"
        f"• <b>Voice Notes:</b> Send any voice message ({c['voice']} credits)\n"
        f"• <b>Image Vision:</b> Send any photo/screenshot with a question ({c['vision']} credits)\n"
        f"• /site &lt;idea&gt; — Build &amp; live-host a full website ({c['site']} credits)\n"
        f"• /mysites — Manage &amp; preview your hosted sites\n"
        f"• /xray &lt;url&gt; — REA Site Stack + OpenSEO Audit + 1-tap Rebuild ({c['xray']} credits)\n"
        f"• /ppt &lt;topic&gt; — Downloadable dark PowerPoint deck ({c['ppt']} credits)\n"
        f"• /pdf &lt;topic&gt; — Formatted PDF study notes / report ({c['pdf']} credits)\n"
        f"• /voice &lt;text&gt; — Studio Neural MP3 voiceover ({c['tts']} credits)\n"
        f"• /img &lt;prompt&gt; — Generate Studio HD FLUX images ({c['img']} credits)\n"
        f"• /edit &lt;prompt&gt; — FLUX.2 Photo Editor &amp; Photo-to-Anime (reply to any photo) ({c['edit']} credits)\n"
        f"• /reel &lt;insta_url&gt; — Watch/Download Insta Reels WITHOUT login ({c['media']} credits)\n"
        f"• /reels [topic] — Watch endless vertical Reels inside Telegram, zero login ({c['reels']} credits)\n"
        f"• /instructions &lt;rules&gt; — Set your custom AI instructions\n"
        f"• /search &lt;query&gt; — Web search + Flight/Cab/Shopping links ({c['search']} credits)\n"
        f"• /yt &lt;url&gt; — YouTube summary, script & SEO tags ({c['yt']} credits)\n"
        f"• /repo &lt;github_url&gt; — Analyze any public GitHub repo ({c['repo']} credits)\n"
        f"• /remind &lt;time&gt; &lt;task&gt; — Set smart reminders ({c['remind']} credits)\n"
        f"• /mode — Switch between Auto Mode & Ask Mode\n"
        f"{DIV}\n"
        f"/profile • /apps • /memory • /remember • /plan • /refer"
    )
    help_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                StyledButton(text=f"📢 {stylize('Updates')}", url=Config.UPDATES_URL, style="primary"),
                StyledButton(text=f"💬 {stylize('Support')}", url=Config.SUPPORT_URL, style="primary"),
            ]
        ]
    )
    await message.answer(text, parse_mode="HTML", reply_markup=help_kb, disable_web_page_preview=True)


@router.message(Command("profile"))
async def cmd_profile(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_profile(message, message.from_user.id)


async def _send_profile(target_msg: Message, uid: int):
    user = await db.get_user(uid)
    if not user:
        return
    user = await db.check_and_reset_quota(user)
    unlimited = is_owner(uid) or user.get("is_vip")
    plan_raw = "OWNER" if is_owner(uid) else ("VIP" if user.get("is_vip") else user.get("plan", "free").upper())
    plan_badge = "👑 " + stylize(plan_raw) if unlimited else "⚡ " + stylize(plan_raw)
    credits_str = "♾️ Unlimited" if unlimited else f"💎 {user.get('credits', 0)} / {user.get('credits_max', 500)}"
    reset_str = "Never (VIP/Owner)" if unlimited else format_countdown(user["reset_at"])
    verified_str = "✅ Verified" if user.get("verified") else f"⏳ Trial ({user.get('trial_used', 0)}/{Config.TRIAL_MESSAGES})"
    mode_str = "⚡ Auto Mode" if user.get("action_mode", "ask") == "auto" else "🛡️ Ask Mode"
    full_name = esc(user.get("full_name") or "AZAI User")
    uname = f"@{esc(user['username'])}" if user.get("username") else "—"
    mem_count = len(user.get("facts") or [])
    total_reqs = user.get("total_requests", 0)

    text = (
        f"<b>✨ {BRAND} {stylize('Premium Profile')}</b>\n"
        f"{DIV}\n"
        f"• <b>{stylize('Name')}:</b> {full_name} ({uname})\n"
        f"• <b>{stylize('User ID')}:</b> <code>{uid}</code>\n"
        f"• <b>{stylize('Plan')}:</b> {plan_badge}\n"
        f"• <b>{stylize('Status')}:</b> {verified_str}\n"
        f"• <b>{stylize('Credits')}:</b> {credits_str}\n"
        f"• <b>{stylize('Normal Chat')}:</b> ♾️ Free Unlimited\n"
        f"• <b>{stylize('Next Reset')}:</b> {reset_str}\n"
        f"• <b>{stylize('Action Mode')}:</b> {mode_str}\n"
        f"• <b>{stylize('Memory')}:</b> 🧠 {mem_count} saved facts\n"
        f"• <b>{stylize('Referrals')}:</b> 🎁 {user.get('referrals_count', 0)}  |  <b>{stylize('Requests')}:</b> {total_reqs}"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                StyledButton(text=f"⚡ {stylize('Upgrade')}", callback_data="open_plans", style="success"),
                InlineKeyboardButton(text=f"🔗 {stylize('Apps')}", callback_data="open_apps"),
            ],
            [
                InlineKeyboardButton(text=f"🧠 {stylize('Memory')}", callback_data="open_memory"),
                InlineKeyboardButton(text=f"🎁 {stylize('Refer & Earn')}", callback_data="open_refer"),
            ],
        ]
    )

    # Fetch user's live Telegram Profile Picture (PFP)
    try:
        photos = await target_msg.bot.get_user_profile_photos(uid, limit=1)
        if photos.total_count > 0 and photos.photos:
            pfp_id = photos.photos[0][-1].file_id
            await target_msg.answer_photo(pfp_id, caption=text, parse_mode="HTML", reply_markup=kb)
            return
    except Exception:
        pass

    await send_with_custom_media(target_msg, "profile_pic", text, reply_markup=kb)




# ===========================================================================
# Connected Apps Hub (/apps, /setapp, /delapp) & Permanent Memory (/remember, /memory, /forget)
# ===========================================================================
DEFAULT_CONNECTED_APPS = {
    "github": {"label": "GitHub Manager Bot", "emoji": "🐙", "url": ""},
    "heroku": {"label": "Heroku Manager Bot", "emoji": "🚀", "url": ""},
    "music": {"label": "Dukey Music App", "emoji": "🎵", "url": "https://dukey-app.vercel.app"},
}


async def _get_connected_apps() -> dict:
    saved = await db.get_setting("connected_apps")
    apps = {k: dict(v) for k, v in DEFAULT_CONNECTED_APPS.items()}
    if isinstance(saved, dict):
        for k, v in saved.items():
            if isinstance(v, dict):
                apps[k] = v
    return apps


async def _send_connected_apps(target_msg: Message, uid: int):
    apps = await _get_connected_apps()
    rows = []
    lines = [
        f"<b>🔗 {BRAND} {stylize('Connected Apps & Ecosystem')}</b>",
        DIV,
        "<b>Built-in Live Integrations:</b>",
        "• 🐙 GitHub Repo Analyzer (<code>/repo &lt;url&gt;</code>)",
        "• ▶️ YouTube Analyzer & SEO (<code>/yt &lt;url&gt;</code>)",
        "• 🌐 Live Web & Booking Links (<code>/search &lt;query&gt;</code>)",
        "• 📧 Gmail 6-Digit OTP Verification",
        "",
        "<b>Connected Bots & Apps:</b>",
    ]
    for key, info in apps.items():
        emoji = info.get("emoji", "🔗")
        label = info.get("label", key.title())
        url = (info.get("url") or "").strip()
        if url.startswith(("http://", "https://")):
            lines.append(f"• {emoji} <b>{esc(label)}:</b> ✅ Connected")
            rows.append([InlineKeyboardButton(text=f"{emoji} {stylize('Open ' + label)}", url=url)])
        else:
            lines.append(f"• {emoji} <b>{esc(label)}:</b> ⚪ Link not set yet")

    if is_owner(uid):
        lines.append("")
        lines.append("<i>Owner Tip: Set or add any bot/app link anytime:</i>")
        lines.append("<code>/setapp github https://t.me/YourBot</code>")
        lines.append("<code>/setapp heroku https://t.me/YourHerokuBot</code>")

    kb = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    await target_msg.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@router.message(Command("apps"))
async def cmd_apps(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_connected_apps(message, message.from_user.id)


@router.callback_query(F.data == "open_apps")
async def cb_open_apps(cb: CallbackQuery):
    await cb.answer()
    await _send_connected_apps(cb.message, cb.from_user.id)


@router.message(Command("setapp"))
async def cmd_setapp(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[2].strip().startswith(("http://", "https://")):
        await message.answer(
            "Usage: <code>/setapp github https://t.me/YourGitHubBot</code>\n"
            "You can add any app name (github, heroku, music, drive, channel, etc.).",
            parse_mode="HTML",
        )
        return
    key = parts[1].strip().lower()
    url = parts[2].strip()
    apps = await _get_connected_apps()
    existing = apps.get(key) or {"label": key.title() + " App", "emoji": "🔗", "url": ""}
    existing["url"] = url
    apps[key] = existing
    await db.set_setting("connected_apps", apps)
    await message.answer(
        f"✅ Connected <b>{esc(existing['label'])}</b>!\nLink: <code>{esc(url)}</code>\nUse /apps to view.",
        parse_mode="HTML",
    )


@router.message(Command("delapp"))
async def cmd_delapp(message: Message):
    if not is_owner(message.from_user.id):
        return
    key = message.text.partition(" ")[2].strip().lower()
    if not key:
        await message.answer("Usage: <code>/delapp github</code>", parse_mode="HTML")
        return
    apps = await _get_connected_apps()
    if key in apps:
        apps[key]["url"] = ""
        await db.set_setting("connected_apps", apps)
        await message.answer(f"✅ Cleared link for <code>{esc(key)}</code>.", parse_mode="HTML")
    else:
        await message.answer("App not found.")


async def _send_memory_view(target_msg: Message, uid: int):
    user = await db.get_user(uid)
    facts = (user or {}).get("facts") or []
    hist = await db.get_history(uid, limit=10)
    lines = [
        f"<b>🧠 {BRAND} {stylize('Personal Memory')}</b>",
        DIV,
        f"• <b>{stylize('Active Chat Context')}:</b> {len(hist)} / 20 recent messages",
        f"• <b>{stylize('Permanent Saved Facts')}:</b> {len(facts)} / 15",
        "",
    ]
    if facts:
        for idx, f_item in enumerate(facts, start=1):
            lines.append(f"{idx}. {esc(f_item)}")
    else:
        lines.append("<i>No permanent facts saved yet.</i>")
    lines.append("")
    lines.append("Save anything permanently: <code>/remember My name is Ajay and I build Python bots</code>")
    lines.append("Clear permanent memory: <code>/forget</code>")
    await target_msg.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("memory"))
async def cmd_memory(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_memory_view(message, message.from_user.id)


@router.callback_query(F.data == "open_memory")
async def cb_open_memory(cb: CallbackQuery):
    await cb.answer()
    await _send_memory_view(cb.message, cb.from_user.id)


@router.message(Command("remember"))
async def cmd_remember(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    fact = message.text.partition(" ")[2].strip()
    if not fact:
        await message.answer("Usage: <code>/remember I prefer Hinglish replies and use Termux</code>", parse_mode="HTML")
        return
    uid = message.from_user.id
    user, _ = await db.ensure_user(uid, message.from_user.username or "", message.from_user.full_name or "")
    facts = list(user.get("facts") or [])
    facts.append(fact[:220])
    facts = facts[-15:]
    await db.update_user(uid, {"facts": facts})
    await message.answer(
        f"<b>🧠 {stylize('Memory Saved')}</b>\n{DIV}\nGot it—I'll permanently remember:\n<i>{esc(fact[:220])}</i>",
        parse_mode="HTML",
    )


@router.message(Command("forget"))
async def cmd_forget(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await db.update_user(message.from_user.id, {"facts": []})
    await message.answer("🧠 Permanent saved memories cleared.")


@router.message(Command("daily"))
async def cmd_daily(message: Message):
    uid = message.from_user.id
    user, _ = await db.ensure_user(uid, message.from_user.username or "", message.from_user.full_name or "")
    if not (is_owner(uid) or user.get("is_vip") or user.get("verified")):
        await message.answer("Verify your email first with /verify to unlock daily free credits.")
        return
    if is_owner(uid) or user.get("is_vip"):
        await message.answer(f"<b>🎯 {stylize('Daily Bonus')}</b>\nYou already have Unlimited access!", parse_mode="HTML")
        return
    ok, info = await db.claim_daily_bonus(uid, Config.DAILY_BONUS_CREDITS)
    if ok:
        await message.answer(
            f"<b>🎯 {stylize('Daily Bonus Claimed')}!</b>\n{DIV}\n"
            f"Added <b>+{Config.DAILY_BONUS_CREDITS} credits</b> to your account. Come back in 24 hours for more!",
            parse_mode="HTML",
        )
    else:
        await message.answer(
            f"<b>⏳ {stylize('Already Claimed')}</b>\nCome back in <b>{info}</b> to claim your next +{Config.DAILY_BONUS_CREDITS} credits.",
            parse_mode="HTML",
        )

@router.message(Command("mode"))
async def cmd_mode(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _toggle_mode(message, message.from_user.id)


async def _toggle_mode(target_msg: Message, uid: int):
    user = await db.get_user(uid)
    if not user:
        return
    new_mode = "ask" if user.get("action_mode", "ask") == "auto" else "auto"
    await db.update_user(uid, {"action_mode": new_mode})
    label = (
        f"<b>⚙️ {stylize('Auto Mode Enabled')}</b>\nAZAI will execute tasks automatically without asking every time."
        if new_mode == "auto"
        else f"<b>⚙️ {stylize('Ask Mode Enabled')}</b>\nAZAI will confirm credit cost before running heavy tools."
    )
    await target_msg.answer(label, parse_mode="HTML")


@router.message(Command("reset"))
async def cmd_reset(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await db.clear_history(message.from_user.id)
    await message.answer("Conversation memory cleared.")


@router.message(Command("refer"))
async def cmd_refer(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_refer(message, message.from_user.id)


async def _send_refer(target_msg: Message, uid: int):
    me = await target_msg.bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
    user = await db.get_user(uid)
    count = user.get("referrals_count", 0) if user else 0
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                StyledButton(
                    text=f"📤 {stylize('Share Referral Link')}",
                    url=f"https://t.me/share/url?url={ref_link}&text=Try%20AZAI%20-%20Next-Gen%20AI%20Assistant!",
                    style="success",
                )
            ]
        ]
    )
    await target_msg.answer(
        (
            f"<b>🎁 {stylize('Refer & Earn Free Credits')}</b>\n"
            f"{DIV}\n"
            f"• <b>Per Verified Friend:</b> +{Config.REFERRAL_BONUS_REFERRER} credits (Friend gets +{Config.REFERRAL_BONUS_FRIEND})\n"
            f"• <b>When Friend Upgrades:</b> +20% bonus credits (up to +3,000 credits)\n"
            f"• <b>Your Total Referrals:</b> {count}\n\n"
            f"<b>Your Link:</b>\n<code>{ref_link}</code>"
        ),
        parse_mode="HTML",
        reply_markup=kb,
    )


# ===========================================================================
# Verification Flow
# ===========================================================================
@router.message(Command("verify"))
async def cmd_verify(message: Message):
    if message.chat.type != "private":
        return
    await _start_verify_flow(message, message.from_user.id)


async def _start_verify_flow(target_msg: Message, uid: int):
    user = await db.get_user(uid)
    if user and user.get("verified"):
        await target_msg.answer("Your account is already verified.")
        return
    AWAITING_EMAIL.add(uid)
    AWAITING_OTP.discard(uid)
    await target_msg.answer(
        f"<b>🔐 {stylize('Email Verification')}</b>\n"
        f"{DIV}\n"
        f"Please send your valid Gmail / Outlook address to receive a 6-digit OTP.\n"
        f"<i>Temporary/disposable emails are not accepted.</i>",
        parse_mode="HTML",
    )


# ===========================================================================
# Plans & Billing
# ===========================================================================
@router.message(Command("plan", "upgrade"))
async def cmd_plan(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_plans(message)


async def _send_plans(target_msg: Message):
    p = Config.PLANS
    rows = [
        [StyledButton(text=f"⚡ {stylize('Mini')} — ₹{p['mini']['price_inr']}/mo (2,000 cr)", callback_data="buy_upi:mini", style="primary")],
        [StyledButton(text=f"🚀 {stylize('Pro')} — ₹{p['pro']['price_inr']}/mo (5,000 cr)", callback_data="buy_upi:pro", style="success")],
        [StyledButton(text=f"👑 {stylize('Max')} — ₹{p['max']['price_inr']}/mo (15,000 cr)", callback_data="buy_upi:max", style="success")],
    ]
    if Config.ENABLE_STARS:
        rows.append(
            [
                StyledButton(text=f"⭐ {stylize('Pro')} ({p['pro']['stars']} Stars)", callback_data="buy_stars:pro", style="primary"),
                StyledButton(text=f"⭐ {stylize('Max')} ({p['max']['stars']} Stars)", callback_data="buy_stars:max", style="primary"),
            ]
        )
    rows.append([InlineKeyboardButton(text=f"🎁 {stylize('Refer Friends for Free Credits')}", callback_data="open_refer")])
    caption = (
        f"<b>💎 {BRAND} {stylize('Subscription Plans')}</b>\n"
        f"{DIV}\n"
        f"• <b>Free:</b> {p['free']['credits']} credits / {Config.RESET_DAYS} days\n"
        f"• <b>Mini (₹{p['mini']['price_inr']}/mo):</b> {p['mini']['credits']:,} credits / 30 days\n"
        f"• <b>Pro (₹{p['pro']['price_inr']}/mo):</b> {p['pro']['credits']:,} credits / 30 days + Priority Models\n"
        f"• <b>Max (₹{p['max']['price_inr']}/mo):</b> {p['max']['credits']:,} credits / 30 days + Fastest Priority\n\n"
        f"Select a plan below to pay via UPI QR or Telegram Stars."
    )
    await send_with_custom_media(
        target_msg, "upgrade_pic", caption, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


async def _activate_plan(bot: Bot, user_id: int, plan_key: str) -> None:
    plan = Config.PLANS[plan_key]
    new_reset = (datetime.now(timezone.utc) + timedelta(days=plan["days"])).isoformat()
    await db.update_user(
        user_id,
        {
            "plan": plan_key,
            "credits": plan["credits"],
            "credits_max": plan["credits"],
            "reset_at": new_reset,
            "verified": True,
        },
    )
    user = await db.get_user(user_id)
    ref_by = user.get("referred_by") if user else None
    bonus = plan.get("ref_upgrade_bonus", 0)
    if ref_by and bonus > 0:
        await db.inc_user(ref_by, {"credits": bonus})
        try:
            await bot.send_message(
                ref_by,
                f"<b>🎁 {stylize('Referral Bonus')}!</b>\nYour invited friend upgraded to <b>{plan['name']}</b>. "
                f"<b>+{bonus:,} credits</b> have been added to your account!",
                parse_mode="HTML",
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            user_id,
            f"<b>✅ {stylize('Plan Activated')}</b>\n{DIV}\nYour <b>{plan['name']}</b> is now active with "
            f"<b>{plan['credits']:,} credits</b> for {plan['days']} days.",
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.pre_checkout_query()
async def on_pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_successful_stars_payment(message: Message, bot: Bot):
    payload = message.successful_payment.invoice_payload
    plan_key = payload.replace("stars_", "")
    if plan_key in Config.PLANS:
        await _activate_plan(bot, message.from_user.id, plan_key)
        await send_log(
            bot,
            f"<b>#STARS_PAYMENT</b> | User <code>{message.from_user.id}</code> bought <b>{plan_key.upper()}</b>",
        )


# ===========================================================================
# Feature Commands
# ===========================================================================
def _is_photo_edit_request(text: str) -> bool:
    """Detects natural Hinglish/English photo editing or style-transfer requests."""
    import re as _re
    tl = (text or "").strip().lower()
    if not tl:
        return False
    if tl.startswith("/edit"):
        return True
    return bool(
        _re.search(
            r"\b(edit\s+(?:this|kar\w*|kr\w*|photo|image|pic)|"
            r"(?:anime|ghibli|cartoon|cyberpunk|sketch|oil\s+painting|3d|pixar|gta|cinematic|bw|black\s+and\s+white|portrait|avatar)\s*(?:bana\w*|bna\w*|kar\w*|kr\w*|style|me\s+convert|mein\s+convert|filter|edit)?|"
            r"(?:convert|turn|transform|make)\s+(?:this|it|me|him|her|photo|image)?\s*(?:into|to|in)\b|"
            r"(?:background|bg)\s+(?:change|hata|remove|replace|badal|laga)|"
            r"(?:change|replace|remove|add)\s+(?:the\s+)?(?:background|bg|outfit|clothes|suit|hair|glasses|sunglasses|sky|lighting)|"
            r"(?:suit|jacket|glasses|chashma|cap|crown|hoodie)\s+pehna\w*|"
            r"isko\s+.{2,45}\s+b[ae]?na\w*)\b",
            tl,
        )
    )


async def _run_flux2_edit(message: Message, bot: Bot, user: dict, photo_file_id: str, prompt: str):
    """Downloads a Telegram photo and edits/transforms it via Cloudflare FLUX.2 [dev]."""
    uid = user["user_id"]
    clean_prompt = prompt.strip()
    if clean_prompt.lower().startswith("/edit"):
        clean_prompt = clean_prompt[5:].strip()
    if not clean_prompt:
        await message.answer("Usage: Reply to any photo with <code>/edit turn into high-budget MAPPA anime style</code>", parse_mode="HTML")
        return
    await bot.send_chat_action(message.chat.id, "upload_photo")
    status = await message.answer("🎨 <b>FLUX.2 Studio:</b> Editing your photo...", parse_mode="HTML")
    try:
        file = await bot.get_file(photo_file_id)
        buf = await bot.download_file(file.file_path)
        edited_bytes = await edit_image_flux2(buf.read(), clean_prompt)
        await charge_credits(bot, user, "edit", clean_prompt[:120])
        sent_photo = await message.answer_photo(
            BufferedInputFile(edited_bytes, filename="azai_flux2_edit.png"),
            caption=f"<b>✨ {BRAND} {stylize('FLUX.2 Photo Studio')}</b>\nEdit: {esc(clean_prompt[:180])}",
            parse_mode="HTML",
            reply_markup=_img_style_kb(),
        )
        if sent_photo and sent_photo.photo:
            _LAST_PHOTO_CTX[uid] = {"file_id": sent_photo.photo[-1].file_id, "prompt": clean_prompt}
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#EDIT_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("FLUX.2 Photo Editor is temporarily busy. Your credits were not deducted.")


async def _play_reel_from_queue(target_msg: Message, bot: Bot, user: dict, uid: int):
    """Plays the current reel from the user's No-Login Reels Queue with Next/Audio buttons."""
    q = _REELS_QUEUE.get(uid)
    if not q or not q.get("items"):
        await target_msg.answer("No reels loaded. Run <code>/reels anime</code> or <code>/reels trending</code>!", parse_mode="HTML")
        return
    items = q["items"]
    idx = q.get("idx", 0)
    if idx >= len(items):
        idx = 0
    item = items[idx]
    q["idx"] = (idx + 1) % len(items)
    q["current_url"] = item["url"]

    await bot.send_chat_action(target_msg.chat.id, "upload_video")
    status = await target_msg.answer(f"🎬 Loading Reel ({idx + 1}/{len(items)}) — <i>{esc(q['topic'])}</i>...", parse_mode="HTML")
    try:
        data, fname, title = await download_social_media(item["url"], audio_only=False)
        await charge_credits(bot, user, "reels", q["topic"][:60])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    StyledButton(text=f"⏭️ {stylize('Next Reel')}", callback_data="reels_next", style="success"),
                    StyledButton(text=f"🎵 {stylize('Get MP3')}", callback_data="reels_audio", style="primary"),
                ]
            ]
        )
        await target_msg.answer_video(
            BufferedInputFile(data, filename=fname),
            caption=(
                f"<b>🎬 {BRAND} {stylize('No-Login Reels')}</b>  <code>[{idx + 1}/{len(items)}]</code>\n"
                f"{esc(title or item['title'])}\n"
                f"<i>Topic: #{esc(q['topic'].replace(' ', ''))} • Zero Login</i>"
            ),
            parse_mode="HTML",
            supports_streaming=True,
            reply_markup=kb,
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#REELS_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[StyledButton(text=f"⏭️ {stylize('Try Next Reel')}", callback_data="reels_next", style="success")]]
        )
        await status.edit_text("That reel was unavailable. Tap Next Reel to skip!", reply_markup=kb)


async def _exec_chain(message: Message, bot: Bot, user: dict, steps: list[str], arg: str):
    """
    AZAI v5.0 Multi-Step Chained Agent:
    Runs 2-3 tools sequentially and pipes context from earlier steps into later steps.
    Example: Search -> PDF -> Voiceover MP3.
    """
    uid = user["user_id"]
    total = len(steps)
    labels = {
        "search": "🔍 Live Web Research",
        "xray": "🧬 Website X-Ray",
        "pdf": "📄 PDF Studio",
        "ppt": "📊 PowerPoint Deck",
        "site": "🌐 Live Website",
        "tts": "🎙️ Neural Voiceover",
        "img": "🎨 FLUX HD Image",
    }
    plan_txt = " → ".join(labels.get(s, s.upper()) for s in steps)
    status = await message.answer(
        f"<b>⚡ {BRAND} {stylize('Chained Agent')}</b> ({total} steps)\n"
        f"{DIV}\n"
        f"Plan: {plan_txt}\n\n"
        f"⏳ Starting Step 1/{total}...",
        parse_mode="HTML",
    )
    shared_ctx = ""
    completed: list[str] = []
    try:
        for i, step in enumerate(steps, 1):
            await status.edit_text(
                f"<b>⚡ {BRAND} {stylize('Chained Agent')}</b> ({i}/{total})\n"
                f"{DIV}\n"
                f"Running: <b>{labels.get(step, step.upper())}</b>...",
                parse_mode="HTML",
            )
            if step == "search":
                reply, buttons = await web_search_and_links(arg, is_owner=is_owner(uid))
                shared_ctx = reply[:3500]
                completed.append("🔍 Research")
                kb = (
                    InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in buttons])
                    if buttons else None
                )
                await send_long_text(message, reply, reply_markup=kb)
            elif step == "xray":
                import re as _re
                um = _re.search(r"(https?://[^\s]+)", arg)
                if um:
                    res = await xray_website(um.group(1))
                    shared_ctx = res.get("rebuild_context", "")[:3500]
                    completed.append("🧬 X-Ray")
            elif step == "pdf":
                topic_in = f"{arg}\n\nVerified Research Context:\n{shared_ctx}" if shared_ctx else arg
                pdf_bytes, fname = await generate_pdf_doc(topic_in)
                await message.answer_document(
                    BufferedInputFile(pdf_bytes, filename=fname),
                    caption=f"<b>📄 {BRAND} {stylize('Chain PDF Ready')}</b>",
                    parse_mode="HTML",
                )
                completed.append("📄 PDF")
            elif step == "ppt":
                topic_in = f"{arg}\n\nVerified Research Context:\n{shared_ctx}" if shared_ctx else arg
                pptx_bytes, fname = await generate_pptx_deck(topic_in)
                await message.answer_document(
                    BufferedInputFile(pptx_bytes, filename=fname),
                    caption=f"<b>📊 {BRAND} {stylize('Chain PPT Ready')}</b>",
                    parse_mode="HTML",
                )
                completed.append("📊 PPT")
            elif step == "site":
                await _run_site_build(message, bot, user, arg, ref_ctx=shared_ctx)
                completed.append("🌐 Site")
            elif step == "tts":
                voice_src = shared_ctx[:900] if shared_ctx else arg
                mp3_bytes, label = await generate_tts_mp3(voice_src)
                await message.answer_audio(
                    BufferedInputFile(mp3_bytes, filename="azai_chain_voice.mp3"),
                    title="AZAI Chained Summary",
                    performer=label,
                    caption=f"<b>🎙️ {BRAND} {stylize('Chain Voiceover')}</b> ({esc(label)})",
                    parse_mode="HTML",
                )
                completed.append("🎙️ Voice")
            elif step == "img":
                img_bytes = await generate_image(arg)
                await message.answer_photo(
                    BufferedInputFile(img_bytes, filename="azai_chain_img.png"),
                    caption=f"<b>🎨 {BRAND} {stylize('Chain Visual')}</b>",
                    parse_mode="HTML",
                )
                completed.append("🎨 Image")

        await charge_credits(bot, user, "chain", f"{'+'.join(steps)}: {arg[:60]}")
        await status.edit_text(
            f"<b>✅ {BRAND} {stylize('Chain Complete')}</b>\n"
            f"{DIV}\n"
            f"Executed: {' → '.join(completed)}",
            parse_mode="HTML",
        )
    except Exception as e:
        await send_log(bot, f"<b>#CHAIN_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text(f"Chain stopped at step {len(completed) + 1}. Completed: {', '.join(completed) or 'None'}.")


async def _exec_feature(message: Message, bot: Bot, user: dict, feature: str, arg: str):
    uid = user["user_id"]
    if feature == "img":
        await bot.send_chat_action(message.chat.id, "upload_photo")
        status = await message.answer("Generating HD image...")
        try:
            img_bytes = await generate_image(arg)
            await charge_credits(bot, user, "img", arg)
            sent_img = await message.answer_photo(
                BufferedInputFile(img_bytes, filename="azai_image.png"),
                caption=f"<b>🎨 {stylize('Generated by AZAI')}</b>\nPrompt: {esc(arg[:200])}",
                parse_mode="HTML",
                reply_markup=_img_style_kb(),
            )
            if sent_img and sent_img.photo:
                _LAST_PHOTO_CTX[uid] = {"file_id": sent_img.photo[-1].file_id, "prompt": arg}
            await status.delete()
        except Exception as e:
            await send_log(bot, f"<b>#IMG_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Image generation is temporarily busy. Your credits were not deducted.")

    elif feature == "search":
        await bot.send_chat_action(message.chat.id, "typing")
        status = await message.answer("Searching live web...")
        try:
            reply, buttons = await web_search_and_links(arg, is_owner=is_owner(uid))
            await charge_credits(bot, user, "search", arg)
            kb = (
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in buttons]
                )
                if buttons
                else None
            )
            await edit_or_send_long(status, reply, reply_markup=kb)
        except AIUnavailableError as e:
            await send_log(bot, f"<b>#SEARCH_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
            await status.edit_text(e.user_msg)
        except Exception as e:
            await send_log(bot, f"<b>#SEARCH_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Live web search is temporarily busy. Please try again.")

    elif feature == "yt":
        await bot.send_chat_action(message.chat.id, "typing")
        status = await message.answer("Analyzing YouTube video...")
        try:
            reply = await analyze_youtube(arg, is_owner=is_owner(uid))
            await charge_credits(bot, user, "yt", arg)
            await edit_or_send_long(status, reply)
        except AIUnavailableError as e:
            await send_log(bot, f"<b>#YT_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
            await status.edit_text(e.user_msg)
        except Exception as e:
            await send_log(bot, f"<b>#YT_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            msg = str(e) if isinstance(e, RuntimeError) and "http" not in str(e).lower() else "Could not analyze this YouTube video right now."
            await status.edit_text(msg)

    elif feature == "repo":
        await bot.send_chat_action(message.chat.id, "typing")
        status = await message.answer("Inspecting GitHub repository...")
        try:
            reply = await analyze_github_repo(arg, is_owner=is_owner(uid))
            await charge_credits(bot, user, "repo", arg)
            await edit_or_send_long(status, reply)
        except AIUnavailableError as e:
            await send_log(bot, f"<b>#REPO_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
            await status.edit_text(e.user_msg)
        except Exception as e:
            await send_log(bot, f"<b>#REPO_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            msg = str(e) if isinstance(e, RuntimeError) and "http" not in str(e).lower() else "Could not inspect this repository right now."
            await status.edit_text(msg)

    elif feature == "media_link":
        PENDING_MEDIA_LINKS[uid] = arg
        is_yt = "youtu" in arg.lower()
        rows = [
            [
                StyledButton(text=f"▶️ {stylize('Play Video')}", callback_data="media_act:video", style="success"),
                StyledButton(text=f"🎵 {stylize('Play MP3')}", callback_data="media_act:audio", style="primary"),
            ]
        ]
        if is_yt:
            rows.append([StyledButton(text=f"📝 {stylize('AI Summary & Tags')}", callback_data="media_act:yt", style="primary")])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        reply_fn = message.reply if message.chat.type in ("group", "supergroup") else message.answer
        is_insta = any(h in arg.lower() for h in ("instagram.com", "instagr.am"))
        sub_note = "Zero Instagram login required — play directly here:" if is_insta else "Choose what you want to do with this link:"
        await reply_fn(
            f"<b>🎬 {BRAND} {stylize('No-Login Reel Player' if is_insta else 'Media Link Detected')}</b>\n"
            f"{DIV}\n"
            f"{sub_note}",
            parse_mode="HTML",
            reply_markup=kb,
        )

    elif feature == "reels":
        status = await message.answer(f"🎬 Finding No-Login Reels for <b>{esc(arg)}</b>...", parse_mode="HTML")
        try:
            items = await search_reels_nologin(arg, limit=8)
            if not items:
                await status.edit_text("No public reels found for that topic. Try <code>/reels anime</code> or <code>/reels trending</code>.", parse_mode="HTML")
                return
            _REELS_QUEUE[uid] = {"topic": arg, "items": items, "idx": 0, "current_url": items[0]["url"]}
            await status.delete()
            await _play_reel_from_queue(message, bot, user, uid)
        except Exception as e:
            await send_log(bot, f"<b>#REELS_SEARCH_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Reels feed is temporarily busy. Try again in a moment.")

    elif feature == "remind":
        run_at_utc, task_text = parse_reminder_time(arg)
        run_at_local = run_at_utc.astimezone(LOCAL_TZ)
        await db.add_reminder(user["user_id"], message.chat.id, task_text, run_at_utc.isoformat())
        await charge_credits(bot, user, "remind", task_text)
        reply_fn = message.reply if message.chat.type in ("group", "supergroup") else message.answer
        await reply_fn(
            f"<b>⏰ {stylize('Reminder Scheduled')}</b>\n"
            f"{DIV}\n"
            f"• <b>Task:</b> {esc(task_text)}\n"
            f"• <b>Time (IST):</b> <code>{run_at_local.strftime('%d %b %Y, %I:%M %p')}</code>",
            parse_mode="HTML",
        )

    elif feature == "site":
        await _run_site_build(message, bot, user, arg)

    elif feature == "xray":
        status = await message.answer("🔍 <b>Step 1/2:</b> Fetching live page &amp; DOM...", parse_mode="HTML")
        try:
            await status.edit_text("🧬 <b>Step 2/2:</b> Extracting stack, colors &amp; OpenSEO score...", parse_mode="HTML")
            res = await xray_website(arg)
            await charge_credits(bot, user, "xray", arg[:120])
            _XRAY_CACHE[uid] = res["rebuild_context"]
            issues_txt = (
                "\n".join(f"  ⚠️ {esc(it)}" for it in res["issues"])
                if res["issues"]
                else "  ✅ No major SEO issues found!"
            )
            report = (
                f"<b>🧬 {BRAND} {stylize('Website X-Ray & SEO Audit')}</b>\n"
                f"{DIV}\n"
                f"• <b>Domain:</b> <code>{esc(res['domain'])}</code>\n"
                f"• <b>Title:</b> {esc(res['title'])}\n"
                f"• <b>Tech Stack:</b> {esc(', '.join(res['stack']))}\n"
                f"• <b>Fonts:</b> {esc(', '.join(res['fonts']))}\n"
                f"• <b>Colors:</b> <code>{esc(' '.join(res['colors']))}</code>\n"
                f"• <b>SEO Score:</b> <b>{res['seo_score']}/100</b>\n\n"
                f"<b>Audit Findings:</b>\n{issues_txt}"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[StyledButton(text=f"⚡ {stylize('Build My Own Version')}", callback_data="xray_rebuild", style="success")]]
            )
            await status.edit_text(report, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        except Exception as e:
            await send_log(bot, f"<b>#XRAY_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text(f"Could not inspect URL: {esc(str(e)[:140])}. Credits were not deducted.")

    elif feature == "tts":
        _TTS_CACHE[uid] = arg
        await bot.send_chat_action(message.chat.id, "upload_audio")
        status = await message.answer("🎙️ Synthesizing studio neural voiceover...")
        try:
            mp3_bytes, label = await generate_tts_mp3(arg)
            await charge_credits(bot, user, "tts", arg[:80])
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🇮🇳 Male", callback_data="ttsv:hi_m"),
                        InlineKeyboardButton(text="🇮🇳 Female", callback_data="ttsv:hi_f"),
                        InlineKeyboardButton(text="🇺🇸 Male", callback_data="ttsv:en_m"),
                        InlineKeyboardButton(text="🇺🇸 Female", callback_data="ttsv:en_f"),
                    ]
                ]
            )
            await message.answer_audio(
                BufferedInputFile(mp3_bytes, filename="azai_voiceover.mp3"),
                title="AZAI Studio Voiceover",
                performer=label,
                caption=f"<b>🎙️ {BRAND} {stylize('Voice Studio')}</b>\nVoice: {esc(label)}",
                parse_mode="HTML",
                reply_markup=kb,
            )
            await status.delete()
        except Exception as e:
            await send_log(bot, f"<b>#TTS_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Voice synthesis failed right now. Credits were not deducted.")

    elif feature == "ppt":
        await bot.send_chat_action(message.chat.id, "upload_document")
        status = await message.answer("📊 <b>Step 1/2:</b> Structuring presentation slides...", parse_mode="HTML")
        try:
            await status.edit_text("🎨 <b>Step 2/2:</b> Rendering dark-theme PowerPoint (.pptx)...", parse_mode="HTML")
            pptx_bytes, fname = await generate_pptx_deck(arg)
            await charge_credits(bot, user, "ppt", arg[:80])
            await message.answer_document(
                BufferedInputFile(pptx_bytes, filename=fname),
                caption=f"<b>📊 {BRAND} {stylize('Presentation Ready')}</b>\nTopic: {esc(arg[:120])}",
                parse_mode="HTML",
            )
            await status.delete()
        except Exception as e:
            await send_log(bot, f"<b>#PPT_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Could not generate PowerPoint right now. Credits were not deducted.")

    elif feature == "pdf":
        await bot.send_chat_action(message.chat.id, "upload_document")
        status = await message.answer("📝 <b>Step 1/2:</b> Drafting structured content...", parse_mode="HTML")
        try:
            await status.edit_text("📄 <b>Step 2/2:</b> Rendering formatted PDF document...", parse_mode="HTML")
            pdf_bytes, fname = await generate_pdf_doc(arg)
            await charge_credits(bot, user, "pdf", arg[:80])
            await message.answer_document(
                BufferedInputFile(pdf_bytes, filename=fname),
                caption=f"<b>📄 {BRAND} {stylize('PDF Ready')}</b>\nTopic: {esc(arg[:120])}",
                parse_mode="HTML",
            )
            await status.delete()
        except Exception as e:
            await send_log(bot, f"<b>#PDF_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await status.edit_text("Could not generate PDF right now. Credits were not deducted.")




@router.callback_query(F.data.startswith("media_act:"))
async def cb_media_action(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    action = cb.data.split(":", 1)[1]
    url = PENDING_MEDIA_LINKS.get(uid)
    if not url:
        await cb.answer("Link expired. Please paste the link again.", show_alert=True)
        return
    await cb.answer()
    user = await db.get_user(uid)
    if not user:
        return
    if action == "yt":
        await _exec_feature(cb.message, bot, user, "yt", url)
        return

    is_audio = action == "audio"
    status = await cb.message.answer("Fetching audio..." if is_audio else "Downloading video for in-chat playback...")
    try:
        data, fname, title = await download_social_media(url, audio_only=is_audio)
        await charge_credits(bot, user, "media", url)
        if is_audio:
            await cb.message.answer_audio(
                BufferedInputFile(data, filename=fname),
                title=title,
                caption=f"<b>🎵 {stylize('AZAI Player')}</b> — {esc(title)}",
                parse_mode="HTML",
            )
        else:
            await cb.message.answer_video(
                BufferedInputFile(data, filename=fname),
                caption=f"<b>▶️ {stylize('AZAI Player')}</b> — {esc(title)}",
                parse_mode="HTML",
                supports_streaming=True,
            )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#MEDIA_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        err_kb = None
        if any(h in url.lower() for h in ("instagram.com", "instagr.am")):
            try:
                info = await get_reel_stream_info(url)
                if info.get("embed_url"):
                    err_kb = InlineKeyboardMarkup(
                        inline_keyboard=[[StyledButton(text=f"🌐 {stylize('Watch No-Login Embed')}", url=info["embed_url"], style="primary")]]
                    )
            except Exception:
                pass
        msg = str(e) if isinstance(e, RuntimeError) and "50 MB" in str(e) else "Could not download directly (private or rate-limited). Try the No-Login Embed button below or another public Reel link."
        await status.edit_text(msg, reply_markup=err_kb)


@router.message(Command("img"))
async def cmd_img(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/img futuristic cyberpunk car at night</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "img")
    if user:
        await _exec_feature(message, bot, user, "img", arg)


@router.message(Command("edit"))
async def cmd_edit(message: Message, bot: Bot):
    arg = (message.text or "").partition(" ")[2].strip()
    photo_id = None
    if message.reply_to_message and message.reply_to_message.photo:
        photo_id = message.reply_to_message.photo[-1].file_id
    elif message.photo:
        photo_id = message.photo[-1].file_id
    if not photo_id:
        await message.answer(
            f"<b>✨ {BRAND} {stylize('FLUX.2 Photo Editor')}</b>\n"
            f"{DIV}\n"
            f"Reply to any photo with <code>/edit anime style, neon Tokyo rain</code>\n"
            f"Or send a photo with caption like <i>'isko anime bana de'</i>!",
            parse_mode="HTML",
        )
        return
    user = await guard_access(message, "edit")
    if user:
        await _run_flux2_edit(message, bot, user, photo_id, arg or "enhance into cinematic studio portrait")


@router.message(Command("reel"))
async def cmd_reel(message: Message, bot: Bot):
    url = (message.text or "").partition(" ")[2].strip()
    if not url or not url.startswith("http"):
        await message.answer(
            f"<b>🎬 {BRAND} {stylize('No-Login Insta Reel Player')}</b>\n"
            f"{DIV}\n"
            f"Paste any Instagram Reel link directly in chat or use:\n"
            f"<code>/reel https://www.instagram.com/reel/...</code>\n\n"
            f"<i>Zero Instagram login required!</i>",
            parse_mode="HTML",
        )
        return
    user = await guard_access(message, "media")
    if not user:
        return
    uid = user["user_id"]
    await bot.send_chat_action(message.chat.id, "upload_video")
    status = await message.answer("🎬 Fetching Reel without Instagram login...")
    try:
        data, fname, title = await download_social_media(url, audio_only=False)
        await charge_credits(bot, user, "media", url[:100])
        PENDING_MEDIA_LINKS[uid] = url
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[StyledButton(text=f"🎵 {stylize('Extract MP3 Audio')}", callback_data="media_act:audio", style="primary")]]
        )
        await message.answer_video(
            BufferedInputFile(data, filename=fname),
            caption=f"<b>▶️ {BRAND} {stylize('No-Login Reel')}</b> — {esc(title)}",
            parse_mode="HTML",
            supports_streaming=True,
            reply_markup=kb,
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#REEL_CMD_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        err_kb = None
        try:
            info = await get_reel_stream_info(url)
            if info.get("embed_url"):
                err_kb = InlineKeyboardMarkup(
                    inline_keyboard=[[StyledButton(text=f"🌐 {stylize('Watch No-Login Embed')}", url=info["embed_url"], style="primary")]]
                )
        except Exception:
            pass
        await status.edit_text("Could not download directly (private or blocked). Try the No-Login Embed button below!", reply_markup=err_kb)


@router.message(Command("reels"))
async def cmd_reels(message: Message, bot: Bot):
    topic = (message.text or "").partition(" ")[2].strip() or "trending"
    user = await guard_access(message, "reels")
    if user:
        await _exec_feature(message, bot, user, "reels", topic)


@router.callback_query(F.data == "reels_next")
async def cb_reels_next(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    await cb.answer("Loading next reel...")
    user = await db.get_user(uid)
    if not user:
        return
    await _play_reel_from_queue(cb.message, bot, user, uid)


@router.callback_query(F.data == "reels_audio")
async def cb_reels_audio(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    q = _REELS_QUEUE.get(uid)
    cur_url = q.get("current_url") if q else None
    if not cur_url:
        await cb.answer("Reel expired. Run /reels again.", show_alert=True)
        return
    await cb.answer("Extracting MP3 audio...")
    user = await db.get_user(uid)
    if not user:
        return
    status = await cb.message.answer("🎵 Extracting Reel audio...")
    try:
        data, fname, title = await download_social_media(cur_url, audio_only=True)
        await cb.message.answer_audio(
            BufferedInputFile(data, filename=fname),
            title=title,
            caption=f"<b>🎵 {BRAND} {stylize('Reel Audio')}</b> — {esc(title)}",
            parse_mode="HTML",
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#REELS_AUDIO_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Could not extract audio for this reel.")


@router.callback_query(F.data.startswith("img_restyle:"))
async def cb_img_restyle(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    style_key = cb.data.split(":", 1)[1]
    ctx = _LAST_PHOTO_CTX.get(uid)
    photo_id = None
    if cb.message and cb.message.photo:
        photo_id = cb.message.photo[-1].file_id
    elif ctx:
        photo_id = ctx.get("file_id")
    if not photo_id:
        await cb.answer("Photo expired. Send a new photo!", show_alert=True)
        return
    style_prompts = {
        "anime": "transform into ultra-crisp high-budget MAPPA 2D anime illustration style, vibrant lighting, sharp lineart",
        "cyberpunk": "transform into cinematic neon cyberpunk night scene, glowing cyan and magenta rim lighting, futuristic rain reflections",
        "ghibli": "transform into warm hand-painted Studio Ghibli anime film frame, soft golden sunlight, lush painterly details",
    }
    prompt = style_prompts.get(style_key, f"transform into {style_key} style")
    await cb.answer(f"Applying {style_key.title()} style...")
    user = await db.get_user(uid)
    if user:
        await _run_flux2_edit(cb.message, bot, user, photo_id, prompt)


@router.callback_query(F.data == "img_regen")
async def cb_img_regen(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    ctx = _LAST_PHOTO_CTX.get(uid)
    if not ctx or not ctx.get("prompt"):
        await cb.answer("Prompt expired. Use /img again.", show_alert=True)
        return
    await cb.answer("Regenerating fresh HD variation...")
    user = await db.get_user(uid)
    if user:
        await _exec_feature(cb.message, bot, user, "img", ctx["prompt"])


@router.inline_query()
async def on_inline_query(inline_query: InlineQuery):
    """Inline Mode: Type @Azaiaibot <question> in ANY Telegram chat for instant AI answers!"""
    q = (inline_query.query or "").strip()
    uid = inline_query.from_user.id
    if len(q) < 2:
        results = [
            InlineQueryResultArticle(
                id="azai_help",
                title="⚡ Ask AZAI anything inline...",
                description="Type a question after @Azaiaibot (e.g. @Azaiaibot python decorator explain kar)",
                input_message_content=InputTextMessageContent(
                    message_text=f"<b>⚡ {BRAND} v{Config.APP_VERSION}</b> — Type <code>@Azaiaibot &lt;question&gt;</code> in any chat!",
                    parse_mode="HTML",
                ),
            )
        ]
        await inline_query.answer(results, cache_time=10, is_personal=True)
        return
    try:
        reply, _ = await asyncio.wait_for(
            generate_reply([{"role": "user", "content": q}], is_owner=is_owner(uid)),
            timeout=12.0,
        )
        short_desc = reply.replace("\n", " ")[:120]
        results = [
            InlineQueryResultArticle(
                id=f"azai_{abs(hash(q)) % 100000}",
                title=f"⚡ AZAI Answer: {q[:45]}",
                description=short_desc,
                input_message_content=InputTextMessageContent(
                    message_text=f"<b>Q:</b> {esc(q[:200])}\n\n{esc(reply[:3600])}",
                    parse_mode="HTML",
                ),
            )
        ]
        await inline_query.answer(results, cache_time=15, is_personal=True)
    except Exception:
        await inline_query.answer([], cache_time=2)


@router.message(Command("search"))
async def cmd_search(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/search cheap flights Patna to Delhi</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "search")
    if user:
        await _exec_feature(message, bot, user, "search", arg)


@router.message(Command("yt"))
async def cmd_yt(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/yt https://youtube.com/watch?v=...</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "yt")
    if user:
        await _exec_feature(message, bot, user, "yt", arg)


@router.message(Command("repo"))
async def cmd_repo(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/repo https://github.com/owner/repo</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "repo")
    if user:
        await _exec_feature(message, bot, user, "repo", arg)


@router.message(Command("remind"))
async def cmd_remind(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/remind 20m Check deployment logs</code> or <code>/remind 12:15 Call Ravi</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "remind")
    if user:
        await _exec_feature(message, bot, user, "remind", arg)


@router.message(Command("buildzip"))
async def cmd_buildzip(message: Message, bot: Bot):
    uid = message.from_user.id
    user = await guard_access(message, "zip")
    if not user:
        return
    if not (is_owner(uid) or user.get("is_vip") or user.get("plan") in ("pro", "max")):
        await message.answer("Project ZIP Builder is available on Pro & Max plans. Use /plan to upgrade.")
        return

    arg = message.text.partition(" ")[2].strip()
    if message.reply_to_message and message.reply_to_message.text:
        arg = f"{arg}\n\nReference Details:\n{message.reply_to_message.text}".strip()
    if not arg:
        await message.answer("Usage: <code>/buildzip Telegram weather bot in Python</code> (or reply to forwarded bot messages)", parse_mode="HTML")
        return

    status = await message.answer("Architecting & packaging project ZIP...")
    try:
        zip_bytes, filename = await build_project_zip(arg, is_owner=is_owner(uid))
        await charge_credits(bot, user, "zip", arg)
        await message.answer_document(
            BufferedInputFile(zip_bytes, filename=filename),
            caption=f"<b>📦 {stylize('Project Ready')}</b>\nFile: <code>{filename}</code>",
            parse_mode="HTML",
        )
        await status.delete()
    except Exception as e:
        await status.edit_text(f"ZIP build failed: {e}")


# ===========================================================================
# Hidden Owner-Only Admin Commands
# ===========================================================================
async def _build_owner_dashboard() -> tuple[str, InlineKeyboardMarkup]:
    stats = await db.get_stats()
    providers = ", ".join(Config.active_providers()) or "None"
    free_lim = await db.get_free_limit()
    text = (
        f"<b>👑 {BRAND} {stylize('Owner Control Center')}</b>  <code>[1/5]</code>\n"
        f"{DIV}\n"
        f"• <b>Version:</b> v{Config.APP_VERSION}\n"
        f"• <b>Users:</b> {stats['total']}  |  <b>Verified:</b> {stats['verified']}\n"
        f"• <b>Paid:</b> {stats['paid']}  |  <b>VIPs:</b> {stats['vips']}  |  <b>Banned:</b> {stats['banned']}\n"
        f"• <b>Free 7-Day Limit:</b> {free_lim} credits\n"
        f"• <b>Active AI Providers:</b> {providers}\n"
        f"{DIV}\n"
        f"<i>Use buttons below or Prev/Next to navigate pages.</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                StyledButton(text=f"🩺 {stylize('Live Health')}", callback_data="owner_dash:diag", style="primary"),
                InlineKeyboardButton(text=f"👥 {stylize('Users List')}", callback_data="owner_dash:users:1"),
            ],
            [
                InlineKeyboardButton(text=f"📢 {stylize('Broadcast & Media')}", callback_data="owner_dash:broadcast"),
                InlineKeyboardButton(text=f"⚙️ {stylize('Commands')}", callback_data="owner_dash:cmds"),
            ],
            [
                InlineKeyboardButton(text=f"⬅️ {stylize('Prev')}", callback_data="owner_dash:cmds"),
                StyledButton(text=f"🔄 {stylize('Refresh')}", callback_data="owner_dash:main", style="primary"),
                InlineKeyboardButton(text=f"{stylize('Next')} ➡️", callback_data="owner_dash:diag"),
            ],
            [
                StyledButton(text=f"❌ {stylize('Close')}", callback_data="owner_dash:close", style="danger"),
            ],
        ]
    )
    return text, kb


@router.message(Command("owner", "admin", "stats"))
async def cmd_admin(message: Message):
    if not is_owner(message.from_user.id):
        return
    text, kb = await _build_owner_dashboard()
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("diag", "health"))
async def cmd_diag(message: Message):
    if not is_owner(message.from_user.id):
        return
    status = await message.answer(f"<b>🔍 {stylize('Running Live Diagnostics')}...</b>", parse_mode="HTML")
    lines = await run_diagnostics()
    await status.edit_text(
        f"<b>🩺 {BRAND} {stylize('System Health')}</b>\n{DIV}\n" + "\n".join(lines),
        parse_mode="HTML",
    )

@router.message(Command("addvip"))
async def cmd_addvip(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Usage: <code>/addvip 123456789</code>", parse_mode="HTML")
        return
    tid = int(parts[1])
    await db.ensure_user(tid)
    await db.update_user(tid, {"is_vip": True, "verified": True, "plan": "vip"})
    await message.answer(f"User <code>{tid}</code> granted Unlimited VIP access.", parse_mode="HTML")


@router.message(Command("removevip"))
async def cmd_removevip(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    tid = int(parts[1])
    await db.update_user(tid, {"is_vip": False, "plan": "free"})
    await message.answer(f"VIP access removed from <code>{tid}</code>.", parse_mode="HTML")


@router.message(Command("addcredits"))
async def cmd_addcredits(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 3 or not parts[1].isdigit():
        return
    tid, amt = int(parts[1]), int(parts[2])
    await db.ensure_user(tid)
    await db.inc_user(tid, {"credits": amt})
    await message.answer(f"Added <b>{amt}</b> credits to <code>{tid}</code>.", parse_mode="HTML")


@router.message(Command("setplan"))
async def cmd_setplan(message: Message, bot: Bot):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 3 or not parts[1].isdigit() or parts[2].lower() not in Config.PLANS:
        await message.answer("Usage: <code>/setplan 123456789 pro</code>", parse_mode="HTML")
        return
    tid, plan_key = int(parts[1]), parts[2].lower()
    await db.ensure_user(tid)
    await _activate_plan(bot, tid, plan_key)
    await message.answer(f"Activated <b>{plan_key.upper()}</b> for <code>{tid}</code>.", parse_mode="HTML")


@router.message(Command("setlimit"))
async def cmd_setlimit(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    val = int(parts[1])
    await db.set_setting("free_weekly_credits", val)
    await message.answer(f"Default 7-day free credit limit updated to <b>{val}</b>.", parse_mode="HTML")


@router.message(Command("ban"))
async def cmd_ban(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    await db.update_user(int(parts[1]), {"is_banned": True})
    await message.answer(f"User <code>{parts[1]}</code> banned.", parse_mode="HTML")


@router.message(Command("unban"))
async def cmd_unban(message: Message):
    if not is_owner(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        return
    await db.update_user(int(parts[1]), {"is_banned": False})
    await message.answer(f"User <code>{parts[1]}</code> unbanned.", parse_mode="HTML")


@router.message(Command("setstartpic", "setlimitpic", "setupgradepic", "setverifypic"))
async def cmd_set_media(message: Message):
    if not is_owner(message.from_user.id):
        return
    cmd = message.text.split()[0].lstrip("/").lower()
    key_map = {
        "setstartpic": "start_pic",
        "setlimitpic": "limit_pic",
        "setupgradepic": "upgrade_pic",
        "setverifypic": "verify_pic",
    }
    reply = message.reply_to_message
    if not reply or not (reply.photo or reply.animation):
        await message.answer("Reply to any Photo or GIF with this command to save it permanently.")
        return
    if reply.animation:
        payload = {"type": "animation", "file_id": reply.animation.file_id}
    else:
        payload = {"type": "photo", "file_id": reply.photo[-1].file_id}
    await db.set_setting(key_map[cmd], payload)
    await message.answer(f"Saved custom media for <b>{key_map[cmd]}</b> in database.", parse_mode="HTML")


@router.message(Command("broadcast"))
async def cmd_broadcast(message: Message, bot: Bot):
    if not is_owner(message.from_user.id):
        return
    if not message.reply_to_message:
        await message.answer("Reply to any message with /broadcast to send it to all users.")
        return
    user_ids = await db.all_user_ids()
    sent, failed = 0, 0
    status = await message.answer(f"Broadcasting to {len(user_ids)} users...")
    for uid in user_ids:
        try:
            await message.reply_to_message.copy_to(uid)
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await status.edit_text(f"Broadcast complete. Delivered: {sent} | Failed: {failed}")


# ===========================================================================
# Inline Callback Handlers
# ===========================================================================
@router.callback_query()
async def on_callback(query: CallbackQuery, bot: Bot):
    data = query.data or ""
    uid = query.from_user.id

    if data == "open_profile":
        await query.answer()
        await _send_profile(query.message, uid)
    elif data == "open_plans":
        await query.answer()
        await _send_plans(query.message)
    elif data == "open_refer":
        await query.answer()
        await _send_refer(query.message, uid)
    elif data == "toggle_mode":
        await query.answer()
        await _toggle_mode(query.message, uid)
    elif data == "start_verify":
        await query.answer()
        await _start_verify_flow(query.message, uid)

    elif data.startswith("buy_upi:"):
        plan_key = data.split(":", 1)[1]
        plan = Config.PLANS.get(plan_key)
        if not plan or not Config.UPI_ID:
            await query.answer("UPI is not configured yet.", show_alert=True)
            return
        await query.answer()
        qr_bytes = generate_upi_qr(plan["price_inr"], f"AZAI {plan['name']} UID {uid}")
        AWAITING_UPI_PROOF[uid] = plan_key
        await query.message.answer_photo(
            BufferedInputFile(qr_bytes, filename="azai_upi_qr.png"),
            caption=(
                f"<b>💳 {stylize(plan['name'])} — ₹{plan['price_inr']}</b>\n"
                f"{DIV}\n"
                f"1. Scan the QR code or pay to UPI ID: <code>{Config.UPI_ID}</code>\n"
                f"2. Send your <b>payment screenshot or UTR/Transaction ID</b> right here.\n\n"
                f"<i>Once verified by the owner, your plan activates immediately.</i>"
            ),
            parse_mode="HTML",
        )

    elif data.startswith("buy_stars:"):
        plan_key = data.split(":", 1)[1]
        plan = Config.PLANS.get(plan_key)
        if not plan or not Config.ENABLE_STARS:
            await query.answer("Telegram Stars payment is disabled.", show_alert=True)
            return
        await query.answer()
        await bot.send_invoice(
            chat_id=uid,
            title=f"{Config.APP_NAME} {plan['name']}",
            description=f"{plan['credits']:,} credits for {plan['days']} days",
            payload=f"stars_{plan_key}",
            currency="XTR",
            prices=[LabeledPrice(label=plan["name"], amount=plan["stars"])],
        )

    elif data.startswith("upi_approve:"):
        if not is_owner(uid):
            await query.answer("Owner only.", show_alert=True)
            return
        _, target_uid_s, plan_key = data.split(":")
        target_uid = int(target_uid_s)
        await _activate_plan(bot, target_uid, plan_key)
        await query.answer("Approved!")
        if query.message.photo:
            await query.message.edit_caption(
                caption=(query.message.caption or "") + f"\n\n<b>✅ APPROVED ({plan_key.upper()})</b>",
                parse_mode="HTML",
            )
        else:
            await query.message.edit_text(
                (query.message.text or "") + f"\n\n<b>✅ APPROVED ({plan_key.upper()})</b>",
                parse_mode="HTML",
            )
        await send_log(bot, f"<b>#UPI_APPROVED</b> | User <code>{target_uid}</code> -> <b>{plan_key.upper()}</b>")

    elif data.startswith("upi_reject:"):
        if not is_owner(uid):
            await query.answer("Owner only.", show_alert=True)
            return
        target_uid = int(data.split(":")[1])
        await query.answer("Rejected.")
        try:
            await bot.send_message(
                target_uid,
                "Your UPI payment verification was rejected. Please contact support or send a valid UTR/screenshot.",
            )
        except Exception:
            pass
        if query.message.photo:
            await query.message.edit_caption(
                caption=(query.message.caption or "") + "\n\n<b>❌ REJECTED</b>",
                parse_mode="HTML",
            )
        else:
            await query.message.edit_text(
                (query.message.text or "") + "\n\n<b>❌ REJECTED</b>",
                parse_mode="HTML",
            )

    elif data in ("confirm_action:yes", "confirm_action:auto", "confirm_action:chat"):
        pending = PENDING_CONFIRM.pop(uid, None)
        await query.answer()
        if not pending:
            await query.message.edit_text("Action expired.")
            return
        try:
            await query.message.delete()
        except Exception:
            pass
        user = await db.get_user(uid)
        if not user:
            return
        if data == "confirm_action:auto":
            await db.update_user(uid, {"action_mode": "auto"})
            if pending["feature"] == "chain":
                await _exec_chain(pending["message"], bot, user, pending.get("steps") or [], pending["arg"])
            else:
                await _exec_feature(pending["message"], bot, user, pending["feature"], pending["arg"])
        elif data == "confirm_action:yes":
            if pending["feature"] == "chain":
                await _exec_chain(pending["message"], bot, user, pending.get("steps") or [], pending["arg"])
            else:
                await _exec_feature(pending["message"], bot, user, pending["feature"], pending["arg"])
        else:
            # User chose "Just Chat" — answer normally without running the tool
            orig_msg = pending["message"]
            raw_text = pending.get("raw_text") or pending["arg"]
            await bot.send_chat_action(orig_msg.chat.id, "typing")
            try:
                history = await db.get_history(uid, limit=10)
                history.append({"role": "user", "content": raw_text})
                reply, _ = await generate_reply(
                    history,
                    is_owner=is_owner(uid),
                    user_memory=user.get("facts") or [],
                    preferred_lang=user.get("preferred_lang") or "hinglish",
                    custom_instructions=user.get("custom_instructions") or "",
                )
                await db.append_history(uid, "user", raw_text)
                await db.append_history(uid, "assistant", reply)
                await charge_credits(bot, user, "chat", raw_text)
                await send_long_text(orig_msg, reply)
            except Exception as e:
                await send_log(bot, f"<b>#AI_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
                await orig_msg.answer("AI servers are currently busy. Please try again in a moment.")

    elif data == "claim_daily":
        user = await db.get_user(uid)
        if not user or not (is_owner(uid) or user.get("is_vip") or user.get("verified")):
            await query.answer("Verify your email first with /verify.", show_alert=True)
            return
        if is_owner(uid) or user.get("is_vip"):
            await query.answer("You already have Unlimited access!", show_alert=True)
            return
        ok, info = await db.claim_daily_bonus(uid, Config.DAILY_BONUS_CREDITS)
        if ok:
            await query.answer(f"+{Config.DAILY_BONUS_CREDITS} daily credits added!", show_alert=True)
        else:
            await query.answer(f"Already claimed! Next bonus in {info}.", show_alert=True)

    elif data == "close_msg":
        await query.answer()
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    elif data.startswith("owner_dash:"):
        if not is_owner(uid):
            await query.answer("Owner only.", show_alert=True)
            return
        parts = data.split(":")
        section = parts[1]

        def _nav_kb(prev_cb: str, next_cb: str, extra_row: list[InlineKeyboardButton] | None = None) -> InlineKeyboardMarkup:
            rows = []
            if extra_row:
                rows.append(extra_row)
            rows.append([
                InlineKeyboardButton(text=f"⬅️ {stylize('Prev')}", callback_data=prev_cb),
                StyledButton(text=f"🏠 {stylize('Home')}", callback_data="owner_dash:main", style="primary"),
                InlineKeyboardButton(text=f"{stylize('Next')} ➡️", callback_data=next_cb),
            ])
            rows.append([StyledButton(text=f"❌ {stylize('Close')}", callback_data="owner_dash:close", style="danger")])
            return InlineKeyboardMarkup(inline_keyboard=rows)

        try:
            if section == "close":
                await query.answer()
                await query.message.delete()
                return

            elif section == "main":
                await query.answer("Dashboard")
                text, kb = await _build_owner_dashboard()
                await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
                return

            elif section == "diag":
                await query.answer("Running live check...")
                await query.message.edit_text(
                    f"<b>🔍 {stylize('Running Live Diagnostics')}...</b>", parse_mode="HTML"
                )
                lines = await run_diagnostics()
                kb = _nav_kb(
                    "owner_dash:main",
                    "owner_dash:users:1",
                    extra_row=[StyledButton(text=f"🔄 {stylize('Re-Test APIs')}", callback_data="owner_dash:diag", style="primary")],
                )
                await query.message.edit_text(
                    f"<b>🩺 {BRAND} {stylize('Live System Health')}</b>  <code>[2/5]</code>\n"
                    f"{DIV}\n" + "\n".join(lines),
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return

            elif section == "users":
                await query.answer()
                page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
                per_page = 6
                users, total = await db.get_users_page(page=page, per_page=per_page)
                total_pages = max(1, (total + per_page - 1) // per_page)
                page = min(page, total_pages)

                rows_txt = []
                for u in users:
                    tag = "👑" if u.get("is_vip") else ("✅" if u.get("verified") else "🆕")
                    if u.get("is_banned"):
                        tag = "🚫"
                    raw_name = (u.get("full_name") or "User")[:18]
                    safe_name = esc(raw_name)
                    uid_val = u.get("user_id", 0)
                    plan_val = str(u.get("plan", "free")).upper()
                    cr_val = u.get("credits", 0)
                    rows_txt.append(f"{tag} <b>{safe_name}</b> | <code>{uid_val}</code> | {plan_val} | {cr_val} cr")

                body = "\n".join(rows_txt) if rows_txt else "No users registered yet."
                pager = []
                if page > 1:
                    pager.append(InlineKeyboardButton(text=f"◀️ {stylize('Page')} {page - 1}", callback_data=f"owner_dash:users:{page - 1}"))
                pager.append(InlineKeyboardButton(text=f"📄 {page}/{total_pages}", callback_data=f"owner_dash:users:{page}"))
                if page < total_pages:
                    pager.append(InlineKeyboardButton(text=f"{stylize('Page')} {page + 1} ▶️", callback_data=f"owner_dash:users:{page + 1}"))

                kb = _nav_kb("owner_dash:diag", "owner_dash:broadcast", extra_row=pager)
                await query.message.edit_text(
                    f"<b>👥 {stylize('Users Directory')} ({total})</b>  <code>[3/5]</code>\n"
                    f"{DIV}\n{body}",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return

            elif section in ("broadcast", "media"):
                await query.answer()
                stats = await db.get_stats()
                keys = [
                    ("Start Banner", "start_pic", "/setstartpic"),
                    ("Limit Banner", "limit_pic", "/setlimitpic"),
                    ("Upgrade Banner", "upgrade_pic", "/setupgradepic"),
                    ("Verify Banner", "verify_pic", "/setverifypic"),
                ]
                media_lines = []
                for label, k, cmd in keys:
                    val = await db.get_setting(k)
                    st = "✅ Set" if (isinstance(val, dict) and val.get("file_id")) else "⚪ Default"
                    media_lines.append(f"• <b>{label}:</b> {st} (<code>{cmd}</code>)")
                kb = _nav_kb("owner_dash:users:1", "owner_dash:cmds")
                await query.message.edit_text(
                    f"<b>📢 {stylize('Broadcast & Media')}</b>  <code>[4/5]</code>\n"
                    f"{DIV}\n"
                    f"• <b>Active Audience:</b> {stats['total'] - stats['banned']} users\n"
                    f"• <b>Broadcast:</b> Reply to any text/photo/video with <code>/broadcast</code>\n\n"
                    f"<b>🖼️ {stylize('Custom Banners')}</b> (reply to photo/GIF):\n"
                    + "\n".join(media_lines),
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return

            elif section == "cmds":
                await query.answer()
                kb = _nav_kb("owner_dash:broadcast", "owner_dash:main")
                await query.message.edit_text(
                    f"<b>⚙️ {stylize('All Owner Commands')}</b>  <code>[5/5]</code>\n"
                    f"{DIV}\n"
                    f"• <code>/owner</code> — Open this dashboard\n"
                    f"• <code>/diag</code> — Live API &amp; DB health check\n"
                    f"• <code>/addvip &lt;id&gt;</code> | <code>/removevip &lt;id&gt;</code>\n"
                    f"• <code>/addcredits &lt;id&gt; &lt;amt&gt;</code>\n"
                    f"• <code>/setplan &lt;id&gt; &lt;mini|pro|max&gt;</code>\n"
                    f"• <code>/setlimit &lt;amt&gt;</code> — Change 7-day free quota\n"
                    f"• <code>/ban &lt;id&gt;</code> | <code>/unban &lt;id&gt;</code>\n"
                    f"• <code>/broadcast</code> — Reply to any msg to broadcast\n"
                    f"• <code>/buildzip &lt;idea&gt;</code> — Generate project ZIP",
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                return
        except Exception as e:
            await send_log(bot, f"<b>#DASH_ERROR</b> | <code>{_safe_err(e)}</code>")
            try:
                await query.answer("Updated.", show_alert=False)
            except Exception:
                pass
            return

    elif data == "confirm_action:no":
        PENDING_CONFIRM.pop(uid, None)
        await query.answer("Cancelled.")
        await query.message.edit_text("Action cancelled.")


# ===========================================================================
# Voice, Photo (Vision / UPI Proof), and Natural Smart Chat Handlers
# ===========================================================================
@router.message(F.voice)
async def on_voice(message: Message, bot: Bot):
    user = await guard_access(message, "voice")
    if not user:
        return
    status = await message.answer("Listening...")
    try:
        file = await bot.get_file(message.voice.file_id)
        buf = await bot.download_file(file.file_path)
        transcript = await transcribe_voice(buf.read())
        if not transcript:
            await status.edit_text("Could not hear clearly. Please try again.")
            return
        await status.edit_text(f"<i>Heard: {esc(transcript)}</i>", parse_mode="HTML")

        intent_data = await detect_natural_intent(transcript)
        v_feature = intent_data["intent"]
        v_arg = intent_data["arg"]
        if v_feature != "chat":
            await _exec_feature(message, bot, user, v_feature, v_arg)
            return

        history = await db.get_history(user["user_id"], limit=20)
        history.append({"role": "user", "content": transcript})
        reply, _ = await generate_reply(
            history,
            is_owner=is_owner(user["user_id"]),
            user_memory=user.get("facts") or [],
            preferred_lang=user.get("preferred_lang") or "hinglish",
        )
        await db.append_history(user["user_id"], "user", transcript)
        await db.append_history(user["user_id"], "assistant", reply)
        await charge_credits(bot, user, "voice", transcript)
        await send_long_text(message, reply)
    except AIUnavailableError as e:
        await send_log(bot, f"<b>#VOICE_ERROR</b> | User <code>{user['user_id']}</code>\n<code>{e.debug_msg}</code>")
        await status.edit_text(e.user_msg)
    except Exception as e:
        await send_log(bot, f"<b>#VOICE_ERROR</b> | User <code>{user['user_id']}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Could not process your voice note right now. Please try again.")


@router.message(F.photo)
async def on_photo(message: Message, bot: Bot):
    uid = message.from_user.id

    if uid in AWAITING_UPI_PROOF and message.chat.type == "private":
        plan_key = AWAITING_UPI_PROOF.pop(uid)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    StyledButton(text=f"✅ {stylize('Mini')}", callback_data=f"upi_approve:{uid}:mini", style="success"),
                    StyledButton(text=f"✅ {stylize('Pro')}", callback_data=f"upi_approve:{uid}:pro", style="success"),
                    StyledButton(text=f"✅ {stylize('Max')}", callback_data=f"upi_approve:{uid}:max", style="success"),
                ],
                [StyledButton(text=f"❌ {stylize('Reject')}", callback_data=f"upi_reject:{uid}", style="danger")],
            ]
        )
        if Config.OWNER_ID:
            await bot.send_photo(
                Config.OWNER_ID,
                message.photo[-1].file_id,
                caption=(
                    f"<b>💳 {stylize('New UPI Payment Proof')}</b>\n"
                    f"User: {message.from_user.full_name} (@{message.from_user.username or 'none'})\n"
                    f"User ID: <code>{uid}</code>\n"
                    f"Requested Plan: <b>{plan_key.upper()}</b>\n"
                    f"Note: {message.caption or 'None'}"
                ),
                parse_mode="HTML",
                reply_markup=kb,
            )
        await message.answer("Payment proof submitted! You will be notified as soon as the owner approves it.")
        return

    caption_txt = (message.caption or "").strip()
    if caption_txt and _is_photo_edit_request(caption_txt):
        user = await guard_access(message, "edit")
        if user:
            await _run_flux2_edit(message, bot, user, message.photo[-1].file_id, caption_txt)
        return

    user = await guard_access(message, "vision")
    if not user:
        return
    prompt = caption_txt or "Analyze this image clearly and helpfully."
    status = await message.answer("Analyzing image...")
    try:
        file = await bot.get_file(message.photo[-1].file_id)
        buf = await bot.download_file(file.file_path)
        reply, _ = await generate_reply(
            [{"role": "user", "content": prompt}],
            is_owner=is_owner(uid),
            image_bytes=buf.read(),
        )
        await charge_credits(bot, user, "vision", prompt)
        await edit_or_send_long(status, reply)
    except AIUnavailableError as e:
        await send_log(bot, f"<b>#VISION_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
        await status.edit_text(e.user_msg)
    except Exception as e:
        await send_log(bot, f"<b>#VISION_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Could not analyze this image right now. Please try again.")



@router.message(F.document)
async def on_document(message: Message, bot: Bot):
    uid = message.from_user.id
    user = await guard_access(message, "doc")
    if not user:
        return
    doc = message.document
    if doc.file_size and doc.file_size > 10 * 1024 * 1024:
        await message.answer("File is too large (max 10 MB).")
        return
    await bot.send_chat_action(message.chat.id, "typing")
    status = await message.answer("Reading document...")
    try:
        file = await bot.get_file(doc.file_id)
        buf = await bot.download_file(file.file_path)
        extracted = extract_document_text(buf.read(), doc.file_name or "file.txt")
        user_q = message.caption or "Summarize this file clearly with key points and actionable insights."
        prompt = f"Uploaded File ({doc.file_name}):\n{extracted}\n\nUser Request: {user_q}"
        reply, _ = await generate_reply([{"role": "user", "content": prompt}], is_owner=is_owner(uid))
        await charge_credits(bot, user, "doc", doc.file_name or "document")
        await edit_or_send_long(status, reply)
    except AIUnavailableError as e:
        await send_log(bot, f"<b>#DOC_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
        await status.edit_text(e.user_msg)
    except Exception as e:
        await send_log(bot, f"<b>#DOC_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        msg = str(e) if isinstance(e, RuntimeError) and "http" not in str(e).lower() else "Could not analyze this file right now."
        await status.edit_text(msg)


# ===========================================================================
# AZAI v4.0 Studio Tools: /site, /mysites, /xray, /voice (/tts), /ppt, /pdf, /instructions
# ===========================================================================
_XRAY_CACHE: dict[int, str] = {}
_TTS_CACHE: dict[int, str] = {}


async def _run_site_build(target_msg: Message, bot: Bot, user: dict, idea: str, ref_ctx: str = ""):
    uid = user["user_id"]
    await bot.send_chat_action(target_msg.chat.id, "typing")
    status = await target_msg.answer("⚡ <b>Step 1/3:</b> Designing layout &amp; architecture...", parse_mode="HTML")
    try:
        await asyncio.sleep(0.2)
        await status.edit_text("💻 <b>Step 2/3:</b> Writing responsive HTML/CSS/JS code...", parse_mode="HTML")
        title, html = await generate_website_html(idea, reference_context=ref_ctx)
        await status.edit_text("🌐 <b>Step 3/3:</b> Deploying to AZAI Hosting...", parse_mode="HTML")
        slug = await db.save_site(uid, title, idea, html)
        await charge_credits(bot, user, "site", idea[:100])

        rows = []
        live_line = ""
        if Config.BASE_URL.startswith("https://"):
            live_url = f"{Config.BASE_URL}/s/{slug}"
            live_line = f"\n🌐 <b>Live URL:</b> {live_url}"
            rows.append([StyledButton(text=f"🌐 {stylize('Open Live Site')}", web_app=WebAppInfo(url=live_url), style="primary")])
        elif Config.BASE_URL:
            live_url = f"{Config.BASE_URL}/s/{slug}"
            live_line = f"\n🌐 <b>Local URL:</b> <code>{live_url}</code>"
        rows.append([
            InlineKeyboardButton(text=f"📂 {stylize('My Sites')}", callback_data="open_mysites"),
            StyledButton(text=f"🗑️ {stylize('Delete')}", callback_data=f"delsite:{slug}", style="danger"),
        ])
        kb = InlineKeyboardMarkup(inline_keyboard=rows)
        safe_fn = "".join(ch if ch.isalnum() else "_" for ch in title[:28]).strip("_") or "azai_site"
        await target_msg.answer_document(
            BufferedInputFile(html.encode("utf-8"), filename=f"{safe_fn}.html"),
            caption=(
                f"<b>🚀 {BRAND} {stylize('Site Deployed')}</b>\n"
                f"{DIV}\n"
                f"• <b>Title:</b> {esc(title)}\n"
                f"• <b>Slug:</b> <code>/s/{slug}</code>{live_line}"
            ),
            parse_mode="HTML",
            reply_markup=kb,
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#SITE_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text(f"Could not build site right now: {esc(str(e)[:140])}. Credits were not deducted.")


@router.message(Command("site"))
async def cmd_site(message: Message, bot: Bot):
    idea = message.text.partition(" ")[2].strip()
    if not idea:
        await message.answer(
            "Usage: <code>/site dark neon gaming portfolio for Ajay</code>",
            parse_mode="HTML",
        )
        return
    user = await guard_access(message, "site")
    if user:
        await _run_site_build(message, bot, user, idea)


async def _send_mysites(target_msg: Message, uid: int):
    sites = await db.list_user_sites(uid, limit=15)
    if not sites:
        await target_msg.answer(
            f"<b>🌐 {BRAND} {stylize('My Sites')}</b>\n{DIV}\n"
            f"No hosted sites yet. Build one now:\n<code>/site cyberpunk calculator app</code>",
            parse_mode="HTML",
        )
        return
    lines = [f"<b>🌐 {BRAND} {stylize('My Hosted Sites')} ({len(sites)})</b>\n{DIV}"]
    rows = []
    for i, s in enumerate(sites[:8], 1):
        slug = s["slug"]
        title = esc(s.get("title", "AZAI Site"))
        views = s.get("views", 0)
        lines.append(f"{i}. <b>{title}</b> — <code>/s/{slug}</code> ({views} views)")
        btn_row = []
        if Config.BASE_URL.startswith("https://"):
            btn_row.append(StyledButton(text=f"🌐 {i}. Open", web_app=WebAppInfo(url=f"{Config.BASE_URL}/s/{slug}"), style="primary"))
        btn_row.append(StyledButton(text=f"🗑️ Delete #{i}", callback_data=f"delsite:{slug}", style="danger"))
        rows.append(btn_row)
    await target_msg.answer("\n".join(lines), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(Command("mysites"))
async def cmd_mysites(message: Message):
    await _send_mysites(message, message.from_user.id)


@router.callback_query(F.data == "open_mysites")
async def cb_open_mysites(cb: CallbackQuery):
    await cb.answer()
    await _send_mysites(cb.message, cb.from_user.id)


@router.callback_query(F.data.startswith("delsite:"))
async def cb_delsite(cb: CallbackQuery):
    slug = cb.data.split(":", 1)[1]
    ok = await db.delete_site(cb.from_user.id, slug)
    await cb.answer("Site deleted!" if ok else "Site not found.", show_alert=False)
    if ok:
        try:
            await cb.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass


@router.message(Command("xray"))
async def cmd_xray(message: Message, bot: Bot):
    url = message.text.partition(" ")[2].strip()
    if not url:
        await message.answer("Usage: <code>/xray https://example.com</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "xray")
    if not user:
        return
    uid = user["user_id"]
    status = await message.answer("🔍 <b>Step 1/2:</b> Fetching live page &amp; DOM...", parse_mode="HTML")
    try:
        await status.edit_text("🧬 <b>Step 2/2:</b> Extracting stack, colors &amp; OpenSEO score...", parse_mode="HTML")
        res = await xray_website(url)
        await charge_credits(bot, user, "xray", url[:120])
        _XRAY_CACHE[uid] = res["rebuild_context"]

        issues_txt = (
            "\n".join(f"  ⚠️ {esc(it)}" for it in res["issues"])
            if res["issues"]
            else "  ✅ No major SEO issues found!"
        )
        report = (
            f"<b>🧬 {BRAND} {stylize('Website X-Ray & SEO Audit')}</b>\n"
            f"{DIV}\n"
            f"• <b>Domain:</b> <code>{esc(res['domain'])}</code>\n"
            f"• <b>Title:</b> {esc(res['title'])}\n"
            f"• <b>Tech Stack:</b> {esc(', '.join(res['stack']))}\n"
            f"• <b>Fonts:</b> {esc(', '.join(res['fonts']))}\n"
            f"• <b>Colors:</b> <code>{esc(' '.join(res['colors']))}</code>\n"
            f"• <b>Headings:</b> H1={res['h1_count']} | H2={res['h2_count']} | Images={res['img_total']} (no-alt: {res['img_missing_alt']})\n"
            f"• <b>SEO Score:</b> <b>{res['seo_score']}/100</b>\n\n"
            f"<b>Audit Findings:</b>\n{issues_txt}"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [StyledButton(text=f"⚡ {stylize('Build My Own Version')}", callback_data="xray_rebuild", style="success")]
            ]
        )
        await status.edit_text(report, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except Exception as e:
        await send_log(bot, f"<b>#XRAY_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text(f"Could not inspect URL: {esc(str(e)[:140])}. Credits were not deducted.")


@router.callback_query(F.data == "xray_rebuild")
async def cb_xray_rebuild(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    ctx = _XRAY_CACHE.get(uid)
    if not ctx:
        await cb.answer("Run /xray <url> again first.", show_alert=True)
        return
    await cb.answer("Building your original version...")
    user = await db.get_user(uid)
    if not user:
        return
    await _run_site_build(cb.message, bot, user, "Build a modern original website with a clean hero, features, and interactive UI", ref_ctx=ctx)


@router.message(Command(commands=["voice", "tts"]))
async def cmd_voice(message: Message, bot: Bot):
    text = message.text.partition(" ")[2].strip()
    if not text:
        await message.answer("Usage: <code>/voice Bhai aaj ka plan solid hai, chalo code karte hain!</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "tts")
    if not user:
        return
    uid = user["user_id"]
    _TTS_CACHE[uid] = text
    await bot.send_chat_action(message.chat.id, "upload_audio")
    status = await message.answer("🎙️ Synthesizing studio neural voiceover...")
    try:
        mp3_bytes, label = await generate_tts_mp3(text)
        await charge_credits(bot, user, "tts", text[:80])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🇮🇳 Male", callback_data="ttsv:hi_m"),
                    InlineKeyboardButton(text="🇮🇳 Female", callback_data="ttsv:hi_f"),
                    InlineKeyboardButton(text="🇺🇸 Male", callback_data="ttsv:en_m"),
                    InlineKeyboardButton(text="🇺🇸 Female", callback_data="ttsv:en_f"),
                ]
            ]
        )
        await message.answer_audio(
            BufferedInputFile(mp3_bytes, filename="azai_voiceover.mp3"),
            title="AZAI Studio Voiceover",
            performer=label,
            caption=f"<b>🎙️ {BRAND} {stylize('Voice Studio')}</b>\nVoice: {esc(label)}",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#TTS_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Voice synthesis failed right now. Credits were not deducted.")


@router.callback_query(F.data.startswith("ttsv:"))
async def cb_tts_switch(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    text = _TTS_CACHE.get(uid)
    if not text:
        await cb.answer("Send /voice <text> first.", show_alert=True)
        return
    vk = cb.data.split(":", 1)[1]
    await cb.answer("Switching voice...")
    try:
        mp3_bytes, label = await generate_tts_mp3(text, voice_key=vk)
        await cb.message.answer_audio(
            BufferedInputFile(mp3_bytes, filename=f"azai_{vk}.mp3"),
            title="AZAI Studio Voiceover",
            performer=label,
            caption=f"<b>🎙️ {BRAND} {stylize('Voice Studio')}</b>\nVoice: {esc(label)}",
            parse_mode="HTML",
        )
    except Exception:
        await cb.message.answer("Could not switch voice right now.")


@router.message(Command("ppt"))
async def cmd_ppt(message: Message, bot: Bot):
    topic = message.text.partition(" ")[2].strip()
    if not topic:
        await message.answer("Usage: <code>/ppt Artificial Intelligence in Civil Engineering</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "ppt")
    if not user:
        return
    uid = user["user_id"]
    await bot.send_chat_action(message.chat.id, "upload_document")
    status = await message.answer("📊 <b>Step 1/2:</b> Structuring presentation slides...", parse_mode="HTML")
    try:
        await status.edit_text("🎨 <b>Step 2/2:</b> Rendering dark-theme PowerPoint (.pptx)...", parse_mode="HTML")
        pptx_bytes, fname = await generate_pptx_deck(topic)
        await charge_credits(bot, user, "ppt", topic[:80])
        await message.answer_document(
            BufferedInputFile(pptx_bytes, filename=fname),
            caption=f"<b>📊 {BRAND} {stylize('Presentation Ready')}</b>\nTopic: {esc(topic[:120])}",
            parse_mode="HTML",
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#PPT_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Could not generate PowerPoint right now. Credits were not deducted.")


@router.message(Command("pdf"))
async def cmd_pdf(message: Message, bot: Bot):
    topic = message.text.partition(" ")[2].strip()
    if not topic:
        await message.answer("Usage: <code>/pdf Python Asyncio Complete Cheat Sheet</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "pdf")
    if not user:
        return
    uid = user["user_id"]
    await bot.send_chat_action(message.chat.id, "upload_document")
    status = await message.answer("📝 <b>Step 1/2:</b> Drafting structured content...", parse_mode="HTML")
    try:
        await status.edit_text("📄 <b>Step 2/2:</b> Rendering formatted PDF document...", parse_mode="HTML")
        pdf_bytes, fname = await generate_pdf_doc(topic)
        await charge_credits(bot, user, "pdf", topic[:80])
        await message.answer_document(
            BufferedInputFile(pdf_bytes, filename=fname),
            caption=f"<b>📄 {BRAND} {stylize('PDF Ready')}</b>\nTopic: {esc(topic[:120])}",
            parse_mode="HTML",
        )
        await status.delete()
    except Exception as e:
        await send_log(bot, f"<b>#PDF_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        await status.edit_text("Could not generate PDF right now. Credits were not deducted.")


@router.message(Command("instructions"))
async def cmd_instructions(message: Message):
    arg = message.text.partition(" ")[2].strip()
    uid = message.from_user.id
    if not arg:
        user = await db.get_user(uid) or {}
        cur = user.get("custom_instructions") or "(None set)"
        await message.answer(
            f"<b>⚙️ {BRAND} {stylize('Custom Instructions')}</b>\n{DIV}\n"
            f"Current: <i>{esc(cur[:600])}</i>\n\n"
            f"Set: <code>/instructions Keep answers short and call me Boss</code>\n"
            f"Clear: <code>/instructions clear</code>",
            parse_mode="HTML",
        )
        return
    if arg.lower() in {"clear", "reset", "off", "none"}:
        await db.set_custom_instructions(uid, "")
        await message.answer("✅ Custom instructions cleared.")
        return
    await db.set_custom_instructions(uid, arg)
    await message.answer(f"✅ Saved your custom instructions:\n<i>{esc(arg[:400])}</i>", parse_mode="HTML")



# ===========================================================================
# Smart Sticker Vision & Owner Custom Sticker Brain (/addsticker, /stickers, /delsticker)
# ===========================================================================
@router.message(Command("addsticker"))
async def cmd_addsticker(message: Message):
    if not is_owner(message.from_user.id):
        return
    if not message.reply_to_message or not message.reply_to_message.sticker:
        await message.answer(
            "Reply to any sticker with mood/tags:\n<code>/addsticker laugh funny comedy</code>",
            parse_mode="HTML",
        )
        return
    tags = message.text.partition(" ")[2].strip()
    if not tags:
        await message.answer(
            "Add mood/trigger tags so AZAI knows when to use it:\n<code>/addsticker savage roast attitude</code>",
            parse_mode="HTML",
        )
        return
    stk = message.reply_to_message.sticker
    total = await db.add_sticker(stk.file_id, stk.emoji or "", tags)
    await message.answer(
        f"✅ <b>Sticker Saved to AZAI Brain!</b>\n"
        f"• Emoji: {stk.emoji or '—'}\n"
        f"• Tags: <code>{esc(tags)}</code>\n"
        f"• Total Saved Stickers: <b>{total}</b>",
        parse_mode="HTML",
    )


@router.message(Command("stickers"))
async def cmd_list_stickers(message: Message):
    if not is_owner(message.from_user.id):
        return
    items = await db.list_stickers(limit=50)
    if not items:
        await message.answer(
            f"<b>🎭 {BRAND} {stylize('Sticker Brain')}</b>\n{DIV}\n"
            f"No stickers saved yet. Reply to any sticker with:\n<code>/addsticker savage attitude</code>",
            parse_mode="HTML",
        )
        return
    lines = [f"<b>🎭 {BRAND} {stylize('Saved Stickers')} ({len(items)})</b>\n{DIV}"]
    for i, it in enumerate(items, 1):
        lines.append(f"{i}. {it.get('emoji', '')} — <code>{esc(it.get('tags', ''))}</code>")
    lines.append(f"\nDelete any: <code>/delsticker 1</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("delsticker"))
async def cmd_del_sticker(message: Message):
    if not is_owner(message.from_user.id):
        return
    raw_idx = message.text.partition(" ")[2].strip()
    if not raw_idx.isdigit():
        await message.answer("Usage: <code>/delsticker 1</code>", parse_mode="HTML")
        return
    ok = await db.delete_sticker_by_index(int(raw_idx))
    await message.answer("✅ Sticker removed." if ok else "Sticker number not found.")


async def _extract_video_vision(
    raw_bytes: bytes,
    suffix: str = ".mp4",
    extract_audio: bool = True,
    max_frames: int = 4,
) -> tuple[Optional[bytes], str]:
    """
    Extract evenly-spaced chronological key frames into a single Vision-ready
    storyboard JPEG grid + optional Groq Whisper audio transcript.
    Gracefully returns (None, "") if ffmpeg/Pillow is unavailable.
    """
    import shutil
    import tempfile
    from pathlib import Path as _Path

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None, ""

    ffprobe_bin = shutil.which("ffprobe")
    grid_bytes: Optional[bytes] = None
    transcript = ""

    with tempfile.TemporaryDirectory(prefix="azai_vid_") as tmpdir:
        tmp = _Path(tmpdir)
        in_path = tmp / f"input{suffix}"
        in_path.write_bytes(raw_bytes)

        # 1. Probe duration if ffprobe is available
        duration = 0.0
        if ffprobe_bin:
            try:
                p = await asyncio.create_subprocess_exec(
                    ffprobe_bin,
                    "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(in_path),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out, _ = await asyncio.wait_for(p.communicate(), timeout=8)
                duration = float((out.decode(errors="ignore").strip() or "0").splitlines()[0])
            except Exception:
                duration = 0.0

        # 2. Extract evenly-spaced key frames
        frame_pat = str(tmp / "frame_%02d.jpg")
        vf = (
            f"fps={max_frames / duration:.4f},scale=360:-2"
            if duration > 0.5
            else "scale=360:-2"
        )
        try:
            p = await asyncio.create_subprocess_exec(
                ffmpeg_bin, "-y", "-i", str(in_path),
                "-vf", vf,
                "-frames:v", str(max_frames),
                "-q:v", "4",
                frame_pat,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(p.communicate(), timeout=20)
        except Exception:
            pass

        frame_files = sorted(tmp.glob("frame_*.jpg"))
        if not frame_files:
            # Fallback: grab first single frame
            try:
                p = await asyncio.create_subprocess_exec(
                    ffmpeg_bin, "-y", "-i", str(in_path),
                    "-frames:v", "1", "-vf", "scale=360:-2",
                    str(tmp / "frame_01.jpg"),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(p.communicate(), timeout=12)
                frame_files = sorted(tmp.glob("frame_*.jpg"))
            except Exception:
                frame_files = []

        # 3. Stitch frames into a crisp chronological storyboard grid
        if frame_files:
            try:
                from PIL import Image

                imgs = [Image.open(f).convert("RGB") for f in frame_files[:max_frames]]
                if len(imgs) == 1:
                    buf = io.BytesIO()
                    imgs[0].save(buf, format="JPEG", quality=85)
                    grid_bytes = buf.getvalue()
                else:
                    cols = 2 if len(imgs) <= 4 else 3
                    rows = (len(imgs) + cols - 1) // cols
                    cell_w = min(440, max(im.width for im in imgs))
                    cell_h = min(360, max(int(im.height * (cell_w / max(1, im.width))) for im in imgs))
                    pad = 6
                    canvas = Image.new(
                        "RGB",
                        (cols * cell_w + (cols + 1) * pad, rows * cell_h + (rows + 1) * pad),
                        (11, 14, 20),
                    )
                    for idx, im in enumerate(imgs):
                        r_i, c_i = divmod(idx, cols)
                        resized = im.copy()
                        resized.thumbnail((cell_w, cell_h))
                        x = pad + c_i * (cell_w + pad) + (cell_w - resized.width) // 2
                        y = pad + r_i * (cell_h + pad) + (cell_h - resized.height) // 2
                        canvas.paste(resized, (x, y))
                    buf = io.BytesIO()
                    canvas.save(buf, format="JPEG", quality=84)
                    grid_bytes = buf.getvalue()
            except Exception:
                grid_bytes = None

        # 4. Extract audio (first 60s) & transcribe via Groq Whisper
        if extract_audio:
            audio_path = tmp / "audio.ogg"
            try:
                p = await asyncio.create_subprocess_exec(
                    ffmpeg_bin, "-y", "-i", str(in_path),
                    "-vn", "-t", "60", "-ac", "1", "-ar", "16000",
                    "-c:a", "libopus", "-b:a", "24k",
                    str(audio_path),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(p.communicate(), timeout=20)
                if audio_path.exists() and 1000 < audio_path.stat().st_size < 18 * 1024 * 1024:
                    transcript = (await transcribe_voice(audio_path.read_bytes(), filename="video_audio.ogg")).strip()
            except Exception:
                transcript = ""

    return grid_bytes, transcript


_RECENT_STICKERS: dict[int, list[str]] = {}


async def _build_sticker_catalog(chat_id: int) -> tuple[list[dict], str]:
    import random as _random

    saved_stickers = await db.list_stickers(limit=40)
    if not saved_stickers:
        return [], ""

    recent = _RECENT_STICKERS.get(chat_id, [])
    # Prefer non-recently-used stickers so AZAI never spams the same sticker back-to-back
    candidates = [s for s in saved_stickers if s.get("file_id") not in recent[-2:]]
    if not candidates:
        candidates = list(saved_stickers)

    # Shuffle order on every call to eliminate LLM "always pick ID 1" bias
    _random.shuffle(candidates)

    catalog_lines = [
        f"ID {i}: emoji={it.get('emoji', '')} | mood/tags={it.get('tags', '')}"
        for i, it in enumerate(candidates, 1)
    ]
    stk_catalog = (
        "\n\nCustom Sticker Library (pick ONLY if its mood/tags genuinely match the vibe; "
        "NEVER pick a sad/crying sticker for a cool, attitude, funny, or hype moment — "
        "if none truly fit, output `STICKER:0`). Put `STICKER:<ID>` on the VERY LAST line:\n"
        + "\n".join(catalog_lines)
    )
    return candidates, stk_catalog


def _extract_chosen_sticker(reply: str) -> tuple[str, int]:
    import re as _re
    chosen_idx = 0
    m = _re.search(r"STICKER\s*:\s*(\d+)", reply, _re.IGNORECASE)
    if m:
        chosen_idx = int(m.group(1))
        reply = _re.sub(r"\n?\*?`?STICKER\s*:\s*\d+`?\*?\s*$", "", reply, flags=_re.IGNORECASE).strip()
    # Strip any leaked English visual narration/stage-direction block like "*The creature in the image looks...*"
    reply = _re.sub(r"^\*[^*]{20,}\*\s*", "", reply, flags=_re.DOTALL).strip()
    reply = _re.sub(r"^\([^)]{20,}\)\s*", "", reply, flags=_re.DOTALL).strip()
    return reply, chosen_idx


def _remember_sent_sticker(chat_id: int, file_id: str) -> None:
    hist = _RECENT_STICKERS.setdefault(chat_id, [])
    hist.append(file_id)
    if len(hist) > 4:
        del hist[:-4]


@router.message(F.sticker)
async def handle_sticker(message: Message, bot: Bot):
    # In groups, respond only when someone replies to AZAI
    if message.chat.type != "private":
        me = await _get_bot_me(bot)
        replied_to_me = (
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.id == me.id
        )
        if not replied_to_me:
            return

    user = await guard_access(message, "chat")
    if not user:
        return
    uid = user["user_id"]
    stk = message.sticker
    await bot.send_chat_action(message.chat.id, "typing")

    img_bytes = None
    is_storyboard = False
    try:
        from PIL import Image

        # Video stickers (.webm): extract 2x2 motion storyboard if ffmpeg is available
        if stk.is_video:
            tg_file = await bot.get_file(stk.file_id)
            raw_buf = io.BytesIO()
            await bot.download_file(tg_file.file_path, destination=raw_buf)
            img_bytes, _ = await _extract_video_vision(
                raw_buf.getvalue(), suffix=".webm", extract_audio=False, max_frames=4
            )
            if img_bytes:
                is_storyboard = True

        # Static sticker OR fallback thumbnail for animated/video stickers
        if not img_bytes:
            target_file_id = (
                stk.file_id if (not stk.is_animated and not stk.is_video)
                else (stk.thumbnail.file_id if stk.thumbnail else None)
            )
            if target_file_id:
                tg_file = await bot.get_file(target_file_id)
                raw_buf = io.BytesIO()
                await bot.download_file(tg_file.file_path, destination=raw_buf)
                im = Image.open(io.BytesIO(raw_buf.getvalue())).convert("RGB")
                out_buf = io.BytesIO()
                im.save(out_buf, format="JPEG", quality=85)
                img_bytes = out_buf.getvalue()
    except Exception:
        img_bytes = None

    saved_stickers, stk_catalog = await _build_sticker_catalog(message.chat.id)
    motion_note = (
        " The attached image is a 2x2 chronological frame grid of this animated video sticker."
        if is_storyboard
        else ""
    )
    prompt = (
        f"The user just sent you a Telegram {'video ' if stk.is_video else ''}sticker "
        f"(emoji: {stk.emoji or 'none'}, pack: {stk.set_name or 'unknown'}).{motion_note} "
        f"STRICT RULES: Output ONLY 1 razor-sharp, natural Roman Hinglish/English reaction line directly to the user. "
        f"NEVER describe or narrate the image, NEVER write *italic descriptions* or stage directions in English, "
        f"and NEVER explain what is inside the sticker — just react naturally like a real human.{stk_catalog}"
    )

    try:
        reply, _ = await generate_reply(
            [{"role": "user", "content": prompt}],
            is_owner=is_owner(uid),
            image_bytes=img_bytes,
            user_memory=user.get("facts") or [],
            preferred_lang=user.get("preferred_lang") or "hinglish",
            custom_instructions=user.get("custom_instructions") or "",
        )
        reply, chosen_idx = _extract_chosen_sticker(reply)

        if reply:
            if message.chat.type != "private":
                await message.reply(reply)
            else:
                await message.answer(reply)

        if 1 <= chosen_idx <= len(saved_stickers):
            fid = saved_stickers[chosen_idx - 1]["file_id"]
            await message.reply_sticker(fid)
            _remember_sent_sticker(message.chat.id, fid)
    except Exception as e:
        await send_log(bot, f"<b>#STICKER_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")


@router.message(F.video | F.video_note | F.animation)
async def handle_video_media(message: Message, bot: Bot):
    """
    Video, Round Video Note & GIF Vision:
    Watches chronological storyboard frames + listens to audio (via Groq Whisper)
    and replies smartly (plus optional matching sticker for GIF/meme reactions).
    """
    caption = (message.caption or "").strip()

    # In groups, respond only when replied to AZAI or explicitly mentioned
    if message.chat.type != "private":
        me = await _get_bot_me(bot)
        replied_to_me = (
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.id == me.id
        )
        mentioned = bool(
            (me.username and f"@{me.username.lower()}" in caption.lower())
            or "azai" in caption.lower()
        )
        if not (replied_to_me or mentioned):
            return

    user = await guard_access(message, "vision")
    if not user:
        return
    uid = user["user_id"]

    if message.video:
        media = message.video
        media_kind = "Telegram video"
        suffix = ".mp4"
        want_audio = True
        max_frames = 6
    elif message.video_note:
        media = message.video_note
        media_kind = "round video note"
        suffix = ".mp4"
        want_audio = True
        max_frames = 4
    else:
        media = message.animation
        media_kind = "animated GIF"
        suffix = ".mp4"
        want_audio = False
        max_frames = 4

    file_size = getattr(media, "file_size", 0) or 0
    if file_size > 20 * 1024 * 1024:
        await message.reply("Video 20 MB se bada hai — thoda chhota ya trimmed clip bhejo toh main dekh kar samajh lunga.")
        return

    duration = getattr(media, "duration", 0) or 0
    await bot.send_chat_action(message.chat.id, "typing")
    status = await message.reply("🎬 Watching clip..." if not message.animation else "🎞️ Watching GIF...")

    grid_bytes: Optional[bytes] = None
    transcript = ""
    used_storyboard = False

    try:
        tg_file = await bot.get_file(media.file_id)
        raw_buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=raw_buf)
        grid_bytes, transcript = await _extract_video_vision(
            raw_buf.getvalue(),
            suffix=suffix,
            extract_audio=want_audio,
            max_frames=max_frames,
        )
        if grid_bytes:
            used_storyboard = True
    except Exception:
        grid_bytes = None

    # Fallback to Telegram thumbnail if ffmpeg is not installed
    if not grid_bytes and getattr(media, "thumbnail", None):
        try:
            from PIL import Image
            tg_thumb = await bot.get_file(media.thumbnail.file_id)
            tbuf = io.BytesIO()
            await bot.download_file(tg_thumb.file_path, destination=tbuf)
            im = Image.open(io.BytesIO(tbuf.getvalue())).convert("RGB")
            obuf = io.BytesIO()
            im.save(obuf, format="JPEG", quality=85)
            grid_bytes = obuf.getvalue()
        except Exception:
            grid_bytes = None

    if not grid_bytes and not transcript:
        await status.edit_text("Is clip ke frames read nahi ho paye. Termux me `ffmpeg` install hai ya nahi check kar lena.")
        return

    saved_stickers: list[dict] = []
    stk_catalog = ""
    if not caption and (message.animation or duration <= 12):
        saved_stickers, stk_catalog = await _build_sticker_catalog(message.chat.id)

    visual_note = (
        "The attached image is a chronological storyboard grid of frames from start to end (left-to-right, top-to-bottom)."
        if used_storyboard
        else "The attached image is a preview thumbnail frame from the clip."
    )
    audio_note = f"\nSpoken audio transcript: \"{transcript[:1200]}\"" if transcript else ""

    if caption:
        user_ask = f"User's question/caption: {caption}"
    elif message.animation:
        user_ask = (
            "No caption was provided. React directly in 1-2 razor-sharp, natural Roman Hinglish/English lines matching the GIF's vibe. "
            "NEVER describe the frames or write *italic English narrations*."
        )
    else:
        user_ask = (
            "No caption was provided. Clearly explain what is happening in this video (combining visuals and any spoken audio) "
            "and drop a sharp, natural reaction in Roman Hinglish/English."
        )

    prompt = (
        f"The user sent a {media_kind} ({duration}s). {visual_note}{audio_note}\n"
        f"{user_ask}{stk_catalog}"
    )

    try:
        reply, engine = await generate_reply(
            [{"role": "user", "content": prompt}],
            is_owner=is_owner(uid),
            image_bytes=grid_bytes,
            user_memory=user.get("facts") or [],
            preferred_lang=user.get("preferred_lang") or "hinglish",
            custom_instructions=user.get("custom_instructions") or "",
        )
        reply, chosen_idx = _extract_chosen_sticker(reply)
        await charge_credits(bot, user, "vision", caption or f"[{media_kind}]")
        await db.append_history(uid, "user", f"[{media_kind}] {caption or transcript[:120] or 'clip'}")
        await db.append_history(uid, "assistant", reply)

        await edit_or_send_long(status, reply)
        if 1 <= chosen_idx <= len(saved_stickers):
            fid = saved_stickers[chosen_idx - 1]["file_id"]
            await message.reply_sticker(fid)
            _remember_sent_sticker(message.chat.id, fid)
    except AIUnavailableError as e:
        await status.edit_text(e.user_msg)
        await send_log(bot, f"<b>#VIDEO_VISION_ERR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
    except Exception as e:
        await status.edit_text("Video analyze karne me error aa gaya. Ek baar aur try karo.")
        await send_log(bot, f"<b>#VIDEO_VISION_ERR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")


async def _try_owner_group_action(message: Message, bot: Bot, text: str) -> bool:
    """
    Owner-ONLY natural-language group moderation (ban, unban, kick, mute, unmute, pin).
    Strictly restricted to Config.OWNER_ID — nobody else can ever trigger this.
    """
    import re as _re
    if not is_owner(message.from_user.id) or message.chat.type not in ("group", "supergroup"):
        return False

    tl = text.lower()
    action = None
    if _re.search(r"\bunban\s*(?:kar\w*|kr\w*|de)?\b", tl):
        action = "unban"
    elif _re.search(r"\bunmute\s*(?:kar\w*|kr\w*|de)?\b|\bbolne\s+de\b", tl):
        action = "unmute"
    elif _re.search(r"\b(ban\s*(?:kar\w*|kr\w*|de|him|her)|uda\s+de\s+isko)\b", tl):
        action = "ban"
    elif _re.search(r"\b(kick\s*(?:kar\w*|kr\w*|de)|nikal\s+de\s+isko|bahar\s+nikal)\b", tl):
        action = "kick"
    elif _re.search(r"\b(mute\s*(?:kar\w*|kr\w*|de)|chup\s+kara\w*)\b", tl):
        action = "mute"
    elif _re.search(r"\bunpin\s*(?:kar\w*|kr\w*|de)?\b", tl):
        action = "unpin"
    elif _re.search(r"\bpin\s*(?:kar\w*|kr\w*|de)\b", tl):
        action = "pin"
    elif _re.search(r"\b(delete\s*(?:kar\w*|kr\w*|de)|del\s*(?:kar\w*|kr\w*|de)|hata\s+de\s+ye|ye\s+msg\s+hata)\b", tl):
        action = "delete"
    elif _re.search(r"\b(admin\s+bana\w*|promote\s*(?:kar\w*|kr\w*|de)?)\b", tl):
        action = "promote"
    elif _re.search(r"\b(admin\s+hata\w*|demote\s*(?:kar\w*|kr\w*|de)?)\b", tl):
        action = "demote"

    if not action:
        return False

    rep = message.reply_to_message
    if action in ("pin", "unpin", "delete"):
        if not rep:
            await message.reply(f"Boss, jis message ko {action} karna hai uspe reply karke bolo.")
            return True
        try:
            if action == "pin":
                await bot.pin_chat_message(message.chat.id, rep.message_id, disable_notification=True)
                await message.reply("📌 Done Boss — message pin kar diya.")
            elif action == "unpin":
                await bot.unpin_chat_message(message.chat.id, rep.message_id)
                await message.reply("📌 Done Boss — message unpin kar diya.")
            else:
                await bot.delete_message(message.chat.id, rep.message_id)
                try:
                    await message.delete()
                except Exception:
                    pass
        except Exception:
            await message.reply(f"{action.title()} nahi ho paya Boss — mujhe is group me required Admin rights chahiye.")
        return True

    if not rep or not rep.from_user:
        await message.reply(f"Boss, jisko <b>{action}</b> karna hai uske message pe reply karke bolo.", parse_mode="HTML")
        return True

    target = rep.from_user
    if target.id == message.from_user.id:
        await message.reply("Khud ko thodi udaunga Boss.")
        return True

    t_name = f"@{target.username}" if target.username else esc(target.full_name)
    try:
        if action == "ban":
            await bot.ban_chat_member(message.chat.id, target.id)
            await message.reply(f"🔨 Done Boss — <b>{t_name}</b> ko group se ban kar diya.", parse_mode="HTML")
        elif action == "unban":
            await bot.unban_chat_member(message.chat.id, target.id, only_if_banned=True)
            await message.reply(f"✅ Done Boss — <b>{t_name}</b> ko unban kar diya.", parse_mode="HTML")
        elif action == "kick":
            await bot.ban_chat_member(message.chat.id, target.id)
            await bot.unban_chat_member(message.chat.id, target.id)
            await message.reply(f"👢 Done Boss — <b>{t_name}</b> ko group se kick kar diya.", parse_mode="HTML")
        elif action == "mute":
            await bot.restrict_chat_member(
                message.chat.id,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
            )
            await message.reply(f"🔇 Done Boss — <b>{t_name}</b> ko mute kar diya.", parse_mode="HTML")
        elif action == "unmute":
            await bot.restrict_chat_member(
                message.chat.id,
                target.id,
                permissions=ChatPermissions(
                    can_send_messages=True,
                    can_send_audios=True,
                    can_send_documents=True,
                    can_send_photos=True,
                    can_send_videos=True,
                    can_send_video_notes=True,
                    can_send_voice_notes=True,
                    can_send_polls=True,
                    can_send_other_messages=True,
                    can_add_web_page_previews=True,
                ),
            )
            await message.reply(f"🔊 Done Boss — <b>{t_name}</b> ko unmute kar diya.", parse_mode="HTML")
        elif action == "promote":
            await bot.promote_chat_member(
                message.chat.id,
                target.id,
                can_delete_messages=True,
                can_restrict_members=True,
                can_pin_messages=True,
                can_invite_users=True,
                can_manage_video_chats=True,
            )
            await message.reply(f"👑 Done Boss — <b>{t_name}</b> ko Admin bana diya.", parse_mode="HTML")
        elif action == "demote":
            await bot.promote_chat_member(
                message.chat.id,
                target.id,
                can_manage_chat=False,
                can_delete_messages=False,
                can_restrict_members=False,
                can_pin_messages=False,
                can_invite_users=False,
                can_manage_video_chats=False,
                can_promote_members=False,
                can_change_info=False,
            )
            await message.reply(f"⬇️ Done Boss — <b>{t_name}</b> se Admin hata diya.", parse_mode="HTML")
    except Exception:
        await message.reply(
            f"Ye action nahi ho paya Boss — ya toh mujhe is group me Admin/Ban rights nahi hain, ya {t_name} khud Admin hai."
        )
    return True


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, bot: Bot):
    uid = message.from_user.id
    text = message.text.strip()

    # STRICT Group Chat Gate: Respond ONLY if replied to AZAI, tagged @bot, or called "azai" by name
    if message.chat.type in ("group", "supergroup"):
        import re as _re
        me = await _get_bot_me(bot)
        replied_to_me = bool(
            message.reply_to_message
            and message.reply_to_message.from_user
            and message.reply_to_message.from_user.id == me.id
        )
        tagged_me = bool(me.username and f"@{me.username.lower()}" in text.lower())
        called_name = bool(_re.search(r"\bazai\b", text.lower()))
        if not (replied_to_me or tagged_me or called_name):
            return
        # Check Owner-Only Natural Group Moderation (ban/kick/mute/unmute/unban/pin)
        if await _try_owner_group_action(message, bot, text):
            return
        # Strip bot's own @username from text so other @usernames stay intact for tagging
        if me.username:
            text = _re.sub(rf"@{_re.escape(me.username)}\b", "", text, flags=_re.IGNORECASE).strip() or text

    if uid in AWAITING_UPI_PROOF and message.chat.type == "private":
        plan_key = AWAITING_UPI_PROOF.pop(uid)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    StyledButton(text=f"✅ {stylize('Mini')}", callback_data=f"upi_approve:{uid}:mini", style="success"),
                    StyledButton(text=f"✅ {stylize('Pro')}", callback_data=f"upi_approve:{uid}:pro", style="success"),
                    StyledButton(text=f"✅ {stylize('Max')}", callback_data=f"upi_approve:{uid}:max", style="success"),
                ],
                [StyledButton(text=f"❌ {stylize('Reject')}", callback_data=f"upi_reject:{uid}", style="danger")],
            ]
        )
        if Config.OWNER_ID:
            await bot.send_message(
                Config.OWNER_ID,
                (
                    f"<b>💳 {stylize('New UPI UTR Submission')}</b>\n"
                    f"User: {message.from_user.full_name} (@{message.from_user.username or 'none'})\n"
                    f"User ID: <code>{uid}</code>\n"
                    f"Requested Plan: <b>{plan_key.upper()}</b>\n"
                    f"UTR / Note: <code>{text}</code>"
                ),
                parse_mode="HTML",
                reply_markup=kb,
            )
        await message.answer("UTR submitted! You will be notified once approved by the owner.")
        return

    if uid in AWAITING_EMAIL and message.chat.type == "private":
        valid, norm_or_err = is_valid_email(text)
        if not valid:
            await message.answer(norm_or_err)
            return
        if await db.is_email_taken(norm_or_err, uid):
            await message.answer(
                "This email is already linked to another Telegram account. "
                "Free tier is limited to one account per email."
            )
            await send_log(bot, f"<b>#FRAUD_ALERT</b> | Duplicate email attempt by <code>{uid}</code>")
            return
        otp = generate_otp()
        try:
            await send_otp_email(text, otp)
        except Exception as e:
            await send_log(bot, f"<b>#SMTP_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
            await message.answer("Could not send OTP email right now. Please try again in a minute.")
            return
        token = await db.create_otp_session(uid, text, otp)
        AWAITING_EMAIL.discard(uid)
        AWAITING_OTP.add(uid)

        if Config.REQUIRE_FINGERPRINT and Config.BASE_URL:
            verify_url = f"{Config.BASE_URL}/verify/{token}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[StyledButton(text=f"🔐 {stylize('Step 1: 1-Tap Device Verify')}", url=verify_url, style="success")]]
            )
            await message.answer(
                f"<b>📩 {stylize('OTP Sent')}</b>\n"
                f"{DIV}\n"
                f"1. Tap the button below to complete quick device verification.\n"
                f"2. Then enter the <b>6-digit OTP</b> sent to your inbox.",
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            await message.answer(
                f"<b>📩 {stylize('OTP Sent')}</b>\n{DIV}\nPlease enter the <b>6-digit OTP</b> sent to your email inbox.",
                parse_mode="HTML",
            )
        return

    if uid in AWAITING_OTP and message.chat.type == "private":
        session = await db.get_otp_by_user(uid)
        if not session:
            AWAITING_OTP.discard(uid)
            await message.answer("Verification session expired. Run /verify to try again.")
            return
        exp = session.get("expires_at")
        if exp:
            exp_dt = datetime.fromisoformat(exp)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if utcnow() > exp_dt:
                await db.delete_otp(uid)
                AWAITING_OTP.discard(uid)
                await message.answer("OTP expired (15 min limit). Please run /verify again.")
                return
        if Config.REQUIRE_FINGERPRINT and Config.BASE_URL and not session.get("device_verified"):
            verify_url = f"{Config.BASE_URL}/verify/{session['token']}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[StyledButton(text=f"🔐 {stylize('Complete 1-Tap Device Verify')}", url=verify_url, style="success")]]
            )
            await message.answer(
                "Please tap the Device Verify button first, then send your 6-digit OTP.",
                reply_markup=kb,
            )
            return
        if text != session["otp"]:
            await message.answer("Incorrect OTP. Please check your inbox (and Spam folder) and try again.")
            return

        await db.update_user(
            uid,
            {
                "verified": True,
                "email": session["email"],
                "email_norm": session["email_norm"],
            },
        )
        await db.delete_otp(uid)
        AWAITING_OTP.discard(uid)

        user = await db.get_user(uid)
        if user and user.get("referred_by") and not user.get("referral_rewarded"):
            ref_id = user["referred_by"]
            await db.inc_user(ref_id, {"credits": Config.REFERRAL_BONUS_REFERRER, "referrals_count": 1})
            await db.inc_user(uid, {"credits": Config.REFERRAL_BONUS_FRIEND})
            await db.update_user(uid, {"referral_rewarded": True})
            try:
                await bot.send_message(
                    ref_id,
                    f"<b>🎁 {stylize('New Verified Referral')}!</b>\nYou earned <b>+{Config.REFERRAL_BONUS_REFERRER} credits</b>.",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        await message.answer(
            f"<b>✅ {stylize('Verification Complete')}</b>\n{DIV}\nYour 7-day free quota is now unlocked. Ask {Config.APP_NAME} anything!",
            parse_mode="HTML",
        )
        await send_log(bot, f"<b>#VERIFIED</b> | User <code>{uid}</code> verified ({session['email']})")
        return

    # Reply-to-Photo FLUX.2 Natural Editing ("azai isko anime bana de" / "background change kar")
    if message.reply_to_message and message.reply_to_message.photo and _is_photo_edit_request(text):
        user = await guard_access(message, "edit")
        if user:
            await _run_flux2_edit(message, bot, user, message.reply_to_message.photo[-1].file_id, text)
        return

    intent_data = await detect_natural_intent(text)
    feature = intent_data["intent"]
    arg = intent_data["arg"]
    chain_steps = intent_data.get("steps") or []

    user = await guard_access(message, feature)
    if not user:
        return

    if feature != "chat":
        # media_link already shows its own interactive Player/MP3/Summary menu
        if feature != "media_link" and user.get("action_mode", "ask") == "ask":
            _FEATURE_META = {
                "img": ("🎨", "HD Image Studio"),
                "site": ("🌐", "Live Website Builder"),
                "xray": ("🧬", "Website X-Ray & SEO Audit"),
                "tts": ("🎙️", "Neural Voice Studio"),
                "ppt": ("📊", "PowerPoint Deck Builder"),
                "pdf": ("📄", "PDF Document Studio"),
                "search": ("🔍", "Live Web Search"),
                "repo": ("💻", "GitHub Repo Inspector"),
                "remind": ("⏰", "Smart Reminder"),
                "reels": ("🎬", "No-Login Reels Feed"),
                "chain": ("⚡", f"Multi-Step Chain ({' → '.join(s.upper() for s in chain_steps)})"),
            }
            icon, title_lbl = _FEATURE_META.get(feature, ("⚡", feature.upper()))
            cost = Config.CREDIT_COSTS.get(feature, 10)
            cost_lbl = "Unlimited (VIP/Owner)" if (is_owner(uid) or user.get("is_vip")) else f"{cost} credits"
            PENDING_CONFIRM[uid] = {
                "feature": feature,
                "arg": arg,
                "steps": chain_steps,
                "raw_text": text,
                "message": message,
            }
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        StyledButton(text=f"✅ {stylize('Yes, Run It')}", callback_data="confirm_action:yes", style="success"),
                        StyledButton(text=f"💬 {stylize('Just Chat')}", callback_data="confirm_action:chat", style="primary"),
                    ],
                    [
                        StyledButton(text=f"⚡ {stylize('Auto Mode')}", callback_data="confirm_action:auto", style="success"),
                        StyledButton(text=f"❌ {stylize('Cancel')}", callback_data="confirm_action:no", style="danger"),
                    ],
                ]
            )
            await message.answer(
                f"<b>⚡ {BRAND} {stylize('Agent Permission')}</b>\n"
                f"{DIV}\n"
                f"• <b>{stylize('Action')}:</b> {icon} {title_lbl}\n"
                f"• <b>{stylize('Task')}:</b> <i>{esc(arg[:110])}</i>\n"
                f"• <b>{stylize('Cost')}:</b> {cost_lbl}\n\n"
                f"Kya main ye execute karun?",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        if feature == "chain":
            await _exec_chain(message, bot, user, chain_steps, arg)
        else:
            await _exec_feature(message, bot, user, feature, arg)
        return

    # Silent Auto-Memory Extraction (remembers user name, goals, preferences automatically)
    try:
        auto_fact = _auto_extract_memory(text)
        if auto_fact:
            existing_facts = user.get("facts") or []
            if not any(auto_fact.lower() in f.lower() for f in existing_facts):
                await db.add_fact(uid, auto_fact)
    except Exception:
        pass

    await bot.send_chat_action(message.chat.id, "typing")
    import time as _time
    reply_fn = message.reply if message.chat.type in ("group", "supergroup") else message.answer
    live_msg = await reply_fn("⚡ ...")
    try:
        history = await db.get_history(uid, limit=10)
        history.append({"role": "user", "content": text})
        reply = ""
        last_edit = 0.0
        async for partial in generate_reply_stream(
            history,
            is_owner=is_owner(uid),
            user_memory=user.get("facts") or [],
            preferred_lang=user.get("preferred_lang") or "hinglish",
            custom_instructions=user.get("custom_instructions") or "",
        ):
            reply = partial
            now_t = _time.monotonic()
            if len(reply) >= 24 and len(reply) < 3800 and (now_t - last_edit) >= 0.55:
                try:
                    await live_msg.edit_text(reply + " ▍")
                    last_edit = now_t
                except Exception:
                    pass
        if not reply.strip():
            raise AIUnavailableError("AI servers are currently busy. Please try again in a moment.")
        await db.append_history(uid, "user", text)
        await db.append_history(uid, "assistant", reply)
        await charge_credits(bot, user, "chat", text)
        await edit_or_send_long(live_msg, reply)
    except AIUnavailableError as e:
        await send_log(bot, f"<b>#AI_ERROR</b> | User <code>{uid}</code>\n<code>{e.debug_msg}</code>")
        try:
            await live_msg.edit_text(e.user_msg)
        except Exception:
            await message.answer(e.user_msg)
    except Exception as e:
        await send_log(bot, f"<b>#AI_ERROR</b> | User <code>{uid}</code>\n<code>{_safe_err(e)}</code>")
        try:
            await live_msg.edit_text("AI servers are currently busy. Please try again in a moment.")
        except Exception:
            await message.answer("AI servers are currently busy. Please try again in a moment.")
