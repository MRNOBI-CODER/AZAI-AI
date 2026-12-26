import asyncio
import logging
import signal
from datetime import timezone

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand, BotCommandScopeDefault
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from bot.handlers import router
from bot.helpers import send_log
from config import Config
from database import db
from ui.fonts import BRAND, stylize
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
        BotCommand(command="daily", description="Claim +25 free daily credits"),
        BotCommand(command="refer", description="Invite friends & earn free credits"),
        BotCommand(command="site", description="Build & live-host an AI website"),
        BotCommand(command="mysites", description="Manage your hosted websites"),
        BotCommand(command="xray", description="Inspect any website stack & SEO"),
        BotCommand(command="ppt", description="Generate downloadable PowerPoint"),
        BotCommand(command="pdf", description="Generate formatted PDF notes"),
        BotCommand(command="voice", description="Generate studio MP3 voiceover"),
        BotCommand(command="img", description="Generate HD AI image"),
        BotCommand(command="instructions", description="Set custom AI instructions"),
        BotCommand(command="apps", description="Connected apps & bots hub"),
        BotCommand(command="memory", description="View permanent AI memory"),
        BotCommand(command="search", description="Live web search & booking links"),
        BotCommand(command="yt", description="YouTube video summary & script"),
        BotCommand(command="repo", description="Analyze a public GitHub repo"),
        BotCommand(command="remind", description="Set a smart IST reminder"),
        BotCommand(command="reset", description="Clear conversation memory"),
    ]
    await bot.set_my_commands(commands, scope=BotCommandScopeDefault())


async def reminder_worker(bot: Bot):
    due = await db.get_due_reminders()
    for r in due:
        try:
            await bot.send_message(
                r["chat_id"],
                f"<b>⏰ {BRAND} {stylize('Reminder')}</b>\n\n{r['text']}",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await db.mark_reminder_done(r["id"])


async def main():
    if not Config.BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing in environment variables.")

    db_status = await db.connect()
    logger.info(f"Database: {db_status}")

    bot = Bot(token=Config.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    await setup_public_commands(bot)

    scheduler = AsyncIOScheduler(timezone=timezone.utc)
    scheduler.add_job(reminder_worker, "interval", seconds=30, args=[bot])
    scheduler.start()

    stats = await db.get_stats()
    providers = ", ".join(Config.active_providers()) or "None"
    await send_log(
        bot,
        (
            f"<b>🚀 {BRAND} v{Config.APP_VERSION} {stylize('Online')}</b>\n"
            f"• <b>Database:</b> {db_status}\n"
            f"• <b>Active AI Providers:</b> {providers}\n"
            f"• <b>Total Users:</b> {stats['total']} | <b>Paid:</b> {stats['paid']}"
        ),
    )
    logger.info(f"{Config.APP_NAME} v{Config.APP_VERSION} online! Active providers: {providers}")

    uv_config = uvicorn.Config(
        web_app, host="0.0.0.0", port=Config.PORT, log_level="warning"
    )
    server = uvicorn.Server(uv_config)
    server.install_signal_handlers = lambda: None  # Let asyncio handle Ctrl+C cleanly

    stop_event = asyncio.Event()

    def _trigger_stop():
        server.should_exit = True
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _trigger_stop)
        except NotImplementedError:
            pass

    web_task = asyncio.create_task(server.serve())
    poll_task = asyncio.create_task(
        dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_signals=False,
        )
    )

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        logger.info("Shutting down AZAI cleanly...")
        server.should_exit = True
        scheduler.shutdown(wait=False)
        for task in (poll_task, web_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(poll_task, web_task, return_exceptions=True)
        await bot.session.close()
        logger.info("AZAI stopped cleanly.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
