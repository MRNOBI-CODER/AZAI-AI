import asyncio
import logging
import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeDefault
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot.handlers import router
from bot.helpers import send_log
from config import Config
from database import db
from web.app import web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("AZAI")


async def setup_public_commands(bot: Bot):
    """Registers ONLY public user commands in Telegram menu (Owner commands stay 100% hidden)."""
    commands = [
        BotCommand(command="start", description="Start AZAI"),
        BotCommand(command="help", description="Features & credit guide"),
        BotCommand(command="profile", description="Check plan & remaining credits"),
        BotCommand(command="plan", description="Upgrade plan (UPI / Stars)"),
        BotCommand(command="mode", description="Switch Auto Mode / Ask Mode"),
        BotCommand(command="verify", description="Verify email to unlock 7-day credits"),
        BotCommand(command="refer", description="Invite friends & earn free credits"),
        BotCommand(command="img", description="Generate AI image"),
        BotCommand(command="video", description="Generate AI video"),
        BotCommand(command="search", description="Live web search & booking links"),
        BotCommand(command="yt", description="YouTube video summary & script"),
        BotCommand(command="repo", description="Analyze a public GitHub repo"),
        BotCommand(command="remind", description="Set a smart reminder"),
        BotCommand(command="reset", description="Clear conversation memory"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())


async def reminder_worker(bot: Bot):
    due = await db.get_due_reminders()
    for r in due:
        try:
            await bot.send_message(
                r["chat_id"],
                f"<b>AZAI Reminder</b>\n\n{r['text']}",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await db.mark_reminder_done(r["id"])


async def run_web_server():
    config = uvicorn.Config(
        web_app, host="0.0.0.0", port=Config.PORT, log_level="warning"
    )
    server = uvicorn.Server(config)
    await server.serve()


async def main():
    if not Config.BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing in environment variables.")

    db_status = await db.connect()
    logger.info(f"Database: {db_status}")

    bot = Bot(token=Config.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    await setup_public_commands(bot)

    scheduler = AsyncIOScheduler()
    scheduler.add_job(reminder_worker, "interval", seconds=30, args=[bot])
    scheduler.start()

    stats = await db.get_stats()
    providers = ", ".join(Config.active_providers()) or "None"
    await send_log(
        bot,
        (
            f"<b>{Config.APP_NAME} v{Config.APP_VERSION} Started</b>\n"
            f"Database: <b>{db_status}</b>\n"
            f"Active AI Providers: <b>{providers}</b>\n"
            f"Total Users: <b>{stats['total']}</b> | Paid: <b>{stats['paid']}</b>"
        ),
    )
    logger.info(f"{Config.APP_NAME} online! Active providers: {providers}")

    await asyncio.gather(
        run_web_server(),
        dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types()),
    )


if __name__ == "__main__":
    asyncio.run(main())
