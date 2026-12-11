"""Main long-polling entrypoint with secret-redacted logging and auto-restart backoff."""

from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from bot.config import AppConfig, load_config
from bot.db import Database
from bot.gemini_client import GeminiClient
from bot.handlers import build_root_router
from bot.handlers.common import BotDeps
from bot.memory import MemoryManager
from bot.quota import QuotaGuard
from bot.router import SmartRouter
from bot.safety import SecretRedactingFilter, redact_secrets

logger = logging.getLogger(__name__)


def configure_logging(config: AppConfig) -> None:
    level = getattr(logging, config.secrets.log_level, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        stream=sys.stdout,
        force=True,
    )
    secret_filter = SecretRedactingFilter(config.secrets.secret_values())
    root = logging.getLogger()
    root.addFilter(secret_filter)
    for handler in root.handlers:
        handler.addFilter(secret_filter)


async def register_bot_commands(bot: Bot) -> None:
    commands = [
        BotCommand(command="start", description="Welcome & quick actions"),
        BotCommand(command="ask", description="Ask anything (works in groups too)"),
        BotCommand(command="summarize", description="Summarize text or a replied message"),
        BotCommand(command="explain", description="Explain a topic or code clearly"),
        BotCommand(command="translate", description="Translate text or a replied message"),
        BotCommand(command="rewrite", description="Polish grammar, tone, or clarity"),
        BotCommand(command="code", description="Write, debug, or review code"),
        BotCommand(command="mode", description="Switch style (Balanced/Concise/Coder/Tutor)"),
        BotCommand(command="reset", description="Clear chat memory for a fresh start"),
        BotCommand(command="usage", description="Check remaining free-tier quota"),
        BotCommand(command="help", description="Show features, tips & commands"),
        BotCommand(command="forgetme", description="Delete all your stored data"),
        BotCommand(command="about", description="About this bot & privacy"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as exc:
        logger.warning("Failed to set bot commands: %s", exc)


async def run_once(config: AppConfig) -> None:
    db = Database(
        db_path=config.secrets.database_path,
        database_url=config.secrets.database_url,
    )
    await db.connect()

    quota = QuotaGuard(db, config)
    router = SmartRouter(config, db, quota)
    gemini = GeminiClient(config, quota)
    memory = MemoryManager(config, db, router, gemini)

    bot = Bot(
        token=config.secrets.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    try:
        me = await bot.me()
        bot_username = config.secrets.bot_username or (me.username or "")
        deps = BotDeps(
            config=config,
            db=db,
            quota=quota,
            router=router,
            gemini=gemini,
            memory=memory,
            bot_username=bot_username,
            bot_id=me.id,
            serverless_mode=False,
        )

        dp = Dispatcher()
        dp["deps"] = deps
        dp.include_router(build_root_router())

        await register_bot_commands(bot)
        logger.info(
            "Started %s (@%s) via long polling (strict_free_tier=%s)",
            config.bot.brand_name,
            bot_username,
            config.zero_cost.strict_free_tier,
        )
        await dp.start_polling(
            bot,
            allowed_updates=["message", "channel_post", "callback_query"],
        )
    finally:
        await bot.session.close()
        await db.close()


async def main() -> None:
    config = load_config()
    configure_logging(config)

    restart_delay = 5
    while True:
        try:
            await run_once(config)
            break  # Clean shutdown
        except (KeyboardInterrupt, SystemExit):
            logger.info("Shutdown signal received.")
            break
        except Exception as exc:
            safe_err = redact_secrets(str(exc), config.secrets.secret_values())
            logger.error(
                "Polling crashed (%s). Restarting in %ds...",
                safe_err,
                restart_delay,
            )
            await asyncio.sleep(restart_delay)
            restart_delay = min(60, restart_delay * 2)


if __name__ == "__main__":
    asyncio.run(main())
