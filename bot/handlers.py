import asyncio
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from bot.helpers import (
    check_cooldown,
    format_countdown,
    is_owner,
    send_log,
    send_with_custom_media,
)
from config import Config
from database import db
from services.ai_router import detect_natural_intent, generate_reply, transcribe_voice
from services.payments import generate_upi_qr
from services.tools import (
    analyze_github_repo,
    analyze_youtube,
    build_project_zip,
    generate_image,
    generate_video,
    parse_reminder_time,
    web_search_and_links,
)
from services.verification import generate_otp, is_valid_email, send_otp_email

router = Router()

# Ephemeral states for simple UX flows (awaiting email, OTP, UTR proof, pending ask confirmation)
AWAITING_EMAIL: set[int] = set()
AWAITING_OTP: set[int] = set()
AWAITING_UPI_PROOF: dict[int, str] = {}  # user_id -> plan_key
PENDING_CONFIRM: dict[int, dict] = {}


# ===========================================================================
# Access & Quota Guard
# ===========================================================================
async def guard_access(message: Message, feature: str) -> Optional[dict]:
    """
    Validates DM/GC scope, ban status, verification, cooldown, and credits.
    Returns updated user dict if allowed, or None if blocked.
    """
    uid = message.from_user.id
    chat_type = message.chat.type

    # Group Chat Lock: Only Owner can use AZAI in GCs
    if chat_type in ("group", "supergroup") and not is_owner(uid):
        return None

    user, _ = await db.ensure_user(
        uid, message.from_user.username or "", message.from_user.full_name or ""
    )
    if user.get("is_banned"):
        await message.answer("Your access to AZAI has been restricted by the administrator.")
        return None

    user = await db.check_and_reset_quota(user)

    # Cooldown check
    rem = check_cooldown(uid)
    if rem > 0:
        await message.answer(f"Please wait {rem:.0f}s before sending your next request.")
        return None

    # Owner & VIP bypass verification and credits
    if is_owner(uid) or user.get("is_vip"):
        return user

    # Trial -> Verification Gate
    if not user.get("verified"):
        if user.get("trial_used", 0) >= Config.TRIAL_MESSAGES:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Verify Gmail & Unlock 500 Free Credits", callback_data="start_verify")]
                ]
            )
            await send_with_custom_media(
                message,
                "verify_pic",
                (
                    f"<b>Free Trial Completed ({Config.TRIAL_MESSAGES}/{Config.TRIAL_MESSAGES})</b>\n\n"
                    f"Verify your email with a quick 6-digit OTP to unlock "
                    f"<b>{await db.get_free_limit()} Free Credits</b> every {Config.RESET_DAYS} days.\n"
                    f"No passwords or Google login required."
                ),
                reply_markup=kb,
            )
            return None
        await db.inc_user(uid, {"trial_used": 1})

    # Credit Check
    cost = Config.CREDIT_COSTS.get(feature, 15)
    if user.get("credits", 0) < cost:
        countdown = format_countdown(user["reset_at"])
        me = await message.bot.get_me()
        ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Upgrade Plan (Pro / Max)", callback_data="open_plans")],
                [
                    InlineKeyboardButton(
                        text="Refer Friends & Earn +100 Credits",
                        url=f"https://t.me/share/url?url={ref_link}&text=Try%20AZAI%20-%20Next-Gen%20AI%20Assistant!",
                    )
                ],
            ]
        )
        await send_with_custom_media(
            message,
            "limit_pic",
            (
                f"<b>Credit Limit Reached</b>\n\n"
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
        await db.inc_user(uid, {"credits": -cost, "total_requests": 1})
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
    new_status = event.new_chat_member.status
    if new_status not in ("member", "administrator"):
        return

    adder = event.from_user
    if is_owner(adder.id):
        await bot.send_message(
            chat.id,
            f"<b>{Config.APP_NAME} Online</b> — Owner mode active in this group.",
            parse_mode="HTML",
        )
        return

    if await db.has_sent_group_promo(chat.id):
        return
    await db.mark_group_promo_sent(chat.id)

    me = await bot.get_me()
    ref_url = f"https://t.me/{me.username}?start=ref_{adder.id}"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"Try {Config.APP_NAME} Free in DM", url=ref_url)]
        ]
    )
    await bot.send_message(
        chat.id,
        (
            f"<b>Meet {Config.APP_NAME} — Your Personal AI Agent</b>\n\n"
            f"Smart Chat • AI Images & Video • Code & Repo Analysis • Web Search • Reminders\n\n"
            f"<i>{Config.APP_NAME} operates privately in DM for your privacy and speed. "
            f"Tap below to start with bonus credits!</i>"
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

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Profile & Credits", callback_data="open_profile"),
                InlineKeyboardButton(text="Upgrade Plan", callback_data="open_plans"),
            ],
            [
                InlineKeyboardButton(text="Action Mode (Auto/Ask)", callback_data="toggle_mode"),
                InlineKeyboardButton(text="Refer & Earn", callback_data="open_refer"),
            ],
        ]
    )
    caption = (
        f"<b>Welcome to {Config.APP_NAME}</b>\n\n"
        f"Your personal AI agent for smart conversations, coding, AI images & video, "
        f"web research, YouTube scripts, GitHub analysis, and smart reminders.\n\n"
        f"Just type naturally in English, Hinglish, or any language—no commands required.\n"
        f"Use /help to view commands and credit rates."
    )
    await send_with_custom_media(message, "start_pic", caption, reply_markup=kb)


@router.message(Command("help"))
async def cmd_help(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    c = Config.CREDIT_COSTS
    text = (
        f"<b>{Config.APP_NAME} — Features & Credit Guide</b>\n\n"
        f"<b>Smart Chat & Voice:</b> Just type or send a voice note ({c['chat']} credits)\n"
        f"<b>Image Vision:</b> Send any photo/screenshot with a question ({c['vision']} credits)\n"
        f"<b>/img &lt;prompt&gt;</b> — Generate AI images ({c['img']} credits)\n"
        f"<b>/video &lt;prompt&gt;</b> — Generate short AI video ({c['video']} credits)\n"
        f"<b>/search &lt;query&gt;</b> — Web search + Flight/Cab/Shopping links ({c['search']} credits)\n"
        f"<b>/yt &lt;url&gt;</b> — YouTube summary, script & SEO tags ({c['yt']} credits)\n"
        f"<b>/repo &lt;github_url&gt;</b> — Analyze any public GitHub repo ({c['repo']} credits)\n"
        f"<b>/remind &lt;time&gt; &lt;task&gt;</b> — Set smart reminders ({c['remind']} credits)\n"
        f"<b>/mode</b> — Switch between Auto Mode & Ask-Before-Action Mode\n"
        f"<b>/profile</b> | <b>/plan</b> | <b>/refer</b> | <b>/verify</b> | <b>/reset</b>"
    )
    await message.answer(text, parse_mode="HTML")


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
    credits_str = "Unlimited" if unlimited else f"{user.get('credits', 0)} / {user.get('credits_max', 500)}"
    reset_str = "Never (VIP/Owner)" if unlimited else format_countdown(user["reset_at"])
    verified_str = "Verified" if user.get("verified") else f"Trial ({user.get('trial_used', 0)}/{Config.TRIAL_MESSAGES})"
    mode_str = "Auto Mode" if user.get("action_mode", "auto") == "auto" else "Ask Mode"

    text = (
        f"<b>{Config.APP_NAME} Account Profile</b>\n\n"
        f"<b>User ID:</b> <code>{uid}</code>\n"
        f"<b>Plan:</b> {user.get('plan', 'free').upper()}\n"
        f"<b>Status:</b> {verified_str}\n"
        f"<b>Credits:</b> {credits_str}\n"
        f"<b>Next Reset:</b> {reset_str}\n"
        f"<b>Action Mode:</b> {mode_str}\n"
        f"<b>Referrals:</b> {user.get('referrals_count', 0)}"
    )
    await target_msg.answer(text, parse_mode="HTML")


@router.message(Command("mode"))
async def cmd_mode(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _toggle_mode(message, message.from_user.id)


async def _toggle_mode(target_msg: Message, uid: int):
    user = await db.get_user(uid)
    if not user:
        return
    new_mode = "ask" if user.get("action_mode", "auto") == "auto" else "auto"
    await db.update_user(uid, {"action_mode": new_mode})
    label = (
        "<b>Auto Mode Enabled</b> — AZAI will execute tasks automatically without asking every time."
        if new_mode == "auto"
        else "<b>Ask Mode Enabled</b> — AZAI will confirm credit cost before running heavy tools."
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
                InlineKeyboardButton(
                    text="Share Referral Link",
                    url=f"https://t.me/share/url?url={ref_link}&text=Try%20AZAI%20-%20Next-Gen%20AI%20Assistant!",
                )
            ]
        ]
    )
    await target_msg.answer(
        (
            f"<b>Refer &amp; Earn Free Credits</b>\n\n"
            f"• <b>Per Verified Friend:</b> +{Config.REFERRAL_BONUS_REFERRER} credits (Friend gets +{Config.REFERRAL_BONUS_FRIEND})\n"
            f"• <b>When Friend Upgrades:</b> +20% bonus credits (up to +3,000 credits)\n"
            f"• <b>Your Total Referrals:</b> {count}\n\n"
            f"<b>Your Link:</b>\n<code>{ref_link}</code>"
        ),
        parse_mode="HTML",
        reply_markup=kb,
    )


# ===========================================================================
# Verification Flow (Email OTP + Optional 1-Tap Device Fingerprint)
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
        "<b>Email Verification</b>\n\n"
        "Please send your valid Gmail / Outlook address to receive a 6-digit OTP.\n"
        "<i>Temporary/disposable emails are not accepted.</i>",
        parse_mode="HTML",
    )


# ===========================================================================
# Plans & Billing (UPI QR + Owner DM Approval + Telegram Stars)
# ===========================================================================
@router.message(Command("plan", "upgrade"))
async def cmd_plan(message: Message):
    if message.chat.type != "private" and not is_owner(message.from_user.id):
        return
    await _send_plans(message)


async def _send_plans(target_msg: Message):
    p = Config.PLANS
    rows = [
        [InlineKeyboardButton(text=f"Mini — ₹{p['mini']['price_inr']}/mo (2,000 cr)", callback_data="buy_upi:mini")],
        [InlineKeyboardButton(text=f"Pro — ₹{p['pro']['price_inr']}/mo (5,000 cr)", callback_data="buy_upi:pro")],
        [InlineKeyboardButton(text=f"Max — ₹{p['max']['price_inr']}/mo (15,000 cr)", callback_data="buy_upi:max")],
    ]
    if Config.ENABLE_STARS:
        rows.append(
            [
                InlineKeyboardButton(text=f"Stars: Pro ({p['pro']['stars']}⭐)", callback_data="buy_stars:pro"),
                InlineKeyboardButton(text=f"Stars: Max ({p['max']['stars']}⭐)", callback_data="buy_stars:max"),
            ]
        )
    rows.append([InlineKeyboardButton(text="Refer Friends for Free Credits", callback_data="open_refer")])
    caption = (
        f"<b>{Config.APP_NAME} Subscription Plans</b>\n\n"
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
    from datetime import timedelta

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
    # Referral Upgrade Commission (+20% bonus credits to referrer)
    user = await db.get_user(user_id)
    ref_by = user.get("referred_by") if user else None
    bonus = plan.get("ref_upgrade_bonus", 0)
    if ref_by and bonus > 0:
        await db.inc_user(ref_by, {"credits": bonus})
        try:
            await bot.send_message(
                ref_by,
                f"<b>Referral Bonus!</b> Your invited friend upgraded to <b>{plan['name']}</b>. "
                f"<b>+{bonus:,} credits</b> have been added to your account!",
                parse_mode="HTML",
            )
        except Exception:
            pass

    try:
        await bot.send_message(
            user_id,
            f"<b>Plan Activated!</b>\n\nYour <b>{plan['name']}</b> is now active with "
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
# Feature Commands (/img, /video, /search, /yt, /repo, /remind, /buildzip)
# ===========================================================================
async def _exec_feature(message: Message, bot: Bot, user: dict, feature: str, arg: str):
    if feature == "img":
        status = await message.answer("Generating image...")
        try:
            img_bytes = await generate_image(arg)
            await charge_credits(bot, user, "img", arg)
            await message.answer_photo(
                BufferedInputFile(img_bytes, filename="azai_image.png"),
                caption=f"<b>Prompt:</b> {arg[:200]}",
                parse_mode="HTML",
            )
            await status.delete()
        except Exception as e:
            await status.edit_text(f"Image generation failed: {e}")

    elif feature == "video":
        status = await message.answer("Generating AI video (this may take 30-60s)...")
        try:
            vid_bytes = await generate_video(arg)
            await charge_credits(bot, user, "video", arg)
            await message.answer_video(
                BufferedInputFile(vid_bytes, filename="azai_video.mp4"),
                caption=f"<b>Prompt:</b> {arg[:200]}",
                parse_mode="HTML",
            )
            await status.delete()
        except Exception as e:
            await status.edit_text(f"Video generation failed: {e}")

    elif feature == "search":
        status = await message.answer("Searching live web...")
        try:
            reply, buttons = await web_search_and_links(arg, is_owner=is_owner(user["user_id"]))
            await charge_credits(bot, user, "search", arg)
            kb = (
                InlineKeyboardMarkup(
                    inline_keyboard=[[InlineKeyboardButton(text=t, url=u)] for t, u in buttons]
                )
                if buttons
                else None
            )
            await status.edit_text(reply[:4000], reply_markup=kb)
        except Exception as e:
            await status.edit_text(f"Search failed: {e}")

    elif feature == "yt":
        status = await message.answer("Analyzing YouTube video...")
        try:
            reply = await analyze_youtube(arg, is_owner=is_owner(user["user_id"]))
            await charge_credits(bot, user, "yt", arg)
            await status.edit_text(reply[:4000])
        except Exception as e:
            await status.edit_text(f"YouTube analysis failed: {e}")

    elif feature == "repo":
        status = await message.answer("Inspecting GitHub repository...")
        try:
            reply = await analyze_github_repo(arg, is_owner=is_owner(user["user_id"]))
            await charge_credits(bot, user, "repo", arg)
            await status.edit_text(reply[:4000])
        except Exception as e:
            await status.edit_text(f"Repo analysis failed: {e}")

    elif feature == "remind":
        run_at, task_text = parse_reminder_time(arg)
        await db.add_reminder(user["user_id"], message.chat.id, task_text, run_at.isoformat())
        await charge_credits(bot, user, "remind", task_text)
        await message.answer(
            f"<b>Reminder Scheduled</b>\nTask: {task_text}\nTime (UTC): <code>{run_at.strftime('%Y-%m-%d %H:%M')}</code>",
            parse_mode="HTML",
        )


@router.message(Command("img"))
async def cmd_img(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/img futuristic cyberpunk car at night</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "img")
    if user:
        await _exec_feature(message, bot, user, "img", arg)


@router.message(Command("video"))
async def cmd_video(message: Message, bot: Bot):
    arg = message.text.partition(" ")[2].strip()
    if not arg:
        await message.answer("Usage: <code>/video cinematic drone shot over mountains</code>", parse_mode="HTML")
        return
    user = await guard_access(message, "video")
    if user:
        await _exec_feature(message, bot, user, "video", arg)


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
        await message.answer("Usage: <code>/remind 20m Check deployment logs</code>", parse_mode="HTML")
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
            caption=f"<b>{filename}</b> is ready.",
            parse_mode="HTML",
        )
        await status.delete()
    except Exception as e:
        await status.edit_text(f"ZIP build failed: {e}")


# ===========================================================================
# Hidden Owner-Only Admin Commands (Hard-Locked to OWNER_ID)
# ===========================================================================
@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_owner(message.from_user.id):
        return
    stats = await db.get_stats()
    providers = ", ".join(Config.active_providers()) or "None"
    free_lim = await db.get_free_limit()
    await message.answer(
        (
            f"<b>{Config.APP_NAME} Owner Control Panel</b>\n\n"
            f"<b>Total Users:</b> {stats['total']}\n"
            f"<b>Verified Users:</b> {stats['verified']}\n"
            f"<b>Paid Users:</b> {stats['paid']} | <b>VIPs:</b> {stats['vips']} | <b>Banned:</b> {stats['banned']}\n"
            f"<b>Free 7-Day Limit:</b> {free_lim} credits\n"
            f"<b>Active AI Providers:</b> {providers}\n\n"
            f"<b>Commands:</b>\n"
            f"<code>/stats</code> | <code>/addvip &lt;id&gt;</code> | <code>/removevip &lt;id&gt;</code>\n"
            f"<code>/addcredits &lt;id&gt; &lt;amt&gt;</code> | <code>/setplan &lt;id&gt; &lt;plan&gt;</code>\n"
            f"<code>/setlimit &lt;amt&gt;</code> | <code>/ban &lt;id&gt;</code> | <code>/unban &lt;id&gt;</code>\n"
            f"<code>/setstartpic</code> | <code>/setlimitpic</code> | <code>/setupgradepic</code> | <code>/setverifypic</code>\n"
            f"<code>/buildzip &lt;idea&gt;</code> | <code>/broadcast</code> (reply)"
        ),
        parse_mode="HTML",
    )


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_owner(message.from_user.id):
        return
    await cmd_admin(message)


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
        await message.answer("Usage: <code>/removevip 123456789</code>", parse_mode="HTML")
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
        await message.answer("Usage: <code>/addcredits 123456789 500</code>", parse_mode="HTML")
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
        await message.answer("Usage: <code>/setplan 123456789 pro</code> (free/mini/pro/max)", parse_mode="HTML")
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
        await message.answer("Usage: <code>/setlimit 500</code>", parse_mode="HTML")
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
                f"<b>{plan['name']} — ₹{plan['price_inr']}</b>\n\n"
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
        await query.message.edit_caption(
            caption=(query.message.caption or "") + f"\n\n<b>APPROVED ({plan_key.upper()})</b>",
            parse_mode="HTML",
        ) if query.message.photo else await query.message.edit_text(
            (query.message.text or "") + f"\n\n<b>APPROVED ({plan_key.upper()})</b>",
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
        await query.message.edit_caption(
            caption=(query.message.caption or "") + "\n\n<b>REJECTED</b>",
            parse_mode="HTML",
        ) if query.message.photo else await query.message.edit_text(
            (query.message.text or "") + "\n\n<b>REJECTED</b>",
            parse_mode="HTML",
        )

    elif data == "confirm_action:yes":
        pending = PENDING_CONFIRM.pop(uid, None)
        await query.answer()
        if not pending:
            await query.message.edit_text("Action expired.")
            return
        await query.message.delete()
        user = await db.get_user(uid)
        if user:
            await _exec_feature(pending["message"], bot, user, pending["feature"], pending["arg"])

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
        history = await db.get_history(user["user_id"])
        history.append({"role": "user", "content": transcript})
        reply, _ = await generate_reply(history, is_owner=is_owner(user["user_id"]))
        await db.append_history(user["user_id"], "user", transcript)
        await db.append_history(user["user_id"], "assistant", reply)
        await charge_credits(bot, user, "voice", transcript)
        await status.edit_text(f"<i>Heard: {transcript}</i>\n\n{reply}"[:4000], parse_mode="HTML")
    except Exception as e:
        await status.edit_text(f"Voice processing failed: {e}")


@router.message(F.photo)
async def on_photo(message: Message, bot: Bot):
    uid = message.from_user.id

    # If user is submitting UPI Payment Screenshot
    if uid in AWAITING_UPI_PROOF and message.chat.type == "private":
        plan_key = AWAITING_UPI_PROOF.pop(uid)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Approve Mini", callback_data=f"upi_approve:{uid}:mini"),
                    InlineKeyboardButton(text="Approve Pro", callback_data=f"upi_approve:{uid}:pro"),
                    InlineKeyboardButton(text="Approve Max", callback_data=f"upi_approve:{uid}:max"),
                ],
                [InlineKeyboardButton(text="Reject", callback_data=f"upi_reject:{uid}")],
            ]
        )
        if Config.OWNER_ID:
            await bot.send_photo(
                Config.OWNER_ID,
                message.photo[-1].file_id,
                caption=(
                    f"<b>New UPI Payment Proof</b>\n"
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

    # Otherwise: Image Vision Analysis
    user = await guard_access(message, "vision")
    if not user:
        return
    prompt = message.caption or "Analyze this image clearly and helpfully."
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
        await status.edit_text(reply[:4000])
    except Exception as e:
        await status.edit_text(f"Image analysis failed: {e}")


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message, bot: Bot):
    uid = message.from_user.id
    text = message.text.strip()

    # 1. Handle UPI Text UTR Submission
    if uid in AWAITING_UPI_PROOF and message.chat.type == "private":
        plan_key = AWAITING_UPI_PROOF.pop(uid)
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Approve Mini", callback_data=f"upi_approve:{uid}:mini"),
                    InlineKeyboardButton(text="Approve Pro", callback_data=f"upi_approve:{uid}:pro"),
                    InlineKeyboardButton(text="Approve Max", callback_data=f"upi_approve:{uid}:max"),
                ],
                [InlineKeyboardButton(text="Reject", callback_data=f"upi_reject:{uid}")],
            ]
        )
        if Config.OWNER_ID:
            await bot.send_message(
                Config.OWNER_ID,
                (
                    f"<b>New UPI UTR Submission</b>\n"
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

    # 2. Handle Email Input for Verification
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
            await message.answer(f"Could not send OTP email right now: {e}")
            return
        token = await db.create_otp_session(uid, text, otp)
        AWAITING_EMAIL.discard(uid)
        AWAITING_OTP.add(uid)

        if Config.REQUIRE_FINGERPRINT and Config.BASE_URL:
            verify_url = f"{Config.BASE_URL}/verify/{token}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Step 1: 1-Tap Device Verify", url=verify_url)]]
            )
            await message.answer(
                "<b>OTP Sent!</b>\n\n"
                "1. Tap the button below to complete quick device verification.\n"
                "2. Then enter the <b>6-digit OTP</b> sent to your inbox.",
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
            await message.answer(
                "<b>OTP Sent!</b>\n\nPlease enter the <b>6-digit OTP</b> sent to your email inbox.",
                parse_mode="HTML",
            )
        return

    # 3. Handle OTP Code Entry
    if uid in AWAITING_OTP and message.chat.type == "private":
        session = await db.get_otp_by_user(uid)
        if not session:
            AWAITING_OTP.discard(uid)
            await message.answer("Verification session expired. Run /verify to try again.")
            return
        if Config.REQUIRE_FINGERPRINT and Config.BASE_URL and not session.get("device_verified"):
            verify_url = f"{Config.BASE_URL}/verify/{session['token']}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Complete 1-Tap Device Verify", url=verify_url)]]
            )
            await message.answer(
                "Please tap the Device Verify button first, then send your 6-digit OTP.",
                reply_markup=kb,
            )
            return
        if text != session["otp"]:
            await message.answer("Incorrect OTP. Please check your inbox (and Spam folder) and try again.")
            return

        # Verification succeeded!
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

        # Grant Referral Bonus if referred
        user = await db.get_user(uid)
        if user and user.get("referred_by") and not user.get("referral_rewarded"):
            ref_id = user["referred_by"]
            await db.inc_user(ref_id, {"credits": Config.REFERRAL_BONUS_REFERRER, "referrals_count": 1})
            await db.inc_user(uid, {"credits": Config.REFERRAL_BONUS_FRIEND})
            await db.update_user(uid, {"referral_rewarded": True})
            try:
                await bot.send_message(
                    ref_id,
                    f"<b>New Verified Referral!</b> You earned <b>+{Config.REFERRAL_BONUS_REFERRER} credits</b>.",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        await message.answer(
            f"<b>Verification Complete!</b>\n\nYour 7-day free quota is now unlocked. Ask {Config.APP_NAME} anything!",
            parse_mode="HTML",
        )
        await send_log(bot, f"<b>#VERIFIED</b> | User <code>{uid}</code> verified ({session['email']})")
        return

    # 4. Natural Intent Detection + Auto/Ask Mode + Smart AI Chat
    intent_data = await detect_natural_intent(text)
    feature = intent_data["intent"]
    arg = intent_data["arg"]

    user = await guard_access(message, feature)
    if not user:
        return

    if feature != "chat":
        if user.get("action_mode", "auto") == "ask" and not (is_owner(uid) or user.get("is_vip")):
            cost = Config.CREDIT_COSTS.get(feature, 15)
            PENDING_CONFIRM[uid] = {"feature": feature, "arg": arg, "message": message}
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text=f"Confirm ({cost} credits)", callback_data="confirm_action:yes"),
                        InlineKeyboardButton(text="Cancel", callback_data="confirm_action:no"),
                    ]
                ]
            )
            await message.answer(
                f"<b>Action Confirmation</b>\nDetected task: <b>{feature.upper()}</b> ({cost} credits). Proceed?",
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        await _exec_feature(message, bot, user, feature, arg)
        return

    # Standard Smart AI Chat
    await bot.send_chat_action(message.chat.id, "typing")
    try:
        history = await db.get_history(uid)
        history.append({"role": "user", "content": text})
        reply, provider = await generate_reply(history, is_owner=is_owner(uid))
        await db.append_history(uid, "user", text)
        await db.append_history(uid, "assistant", reply)
        await charge_credits(bot, user, "chat", text)
        await message.answer(reply[:4000])
    except Exception as e:
        await message.answer(f"AI service is currently busy: {e}")
