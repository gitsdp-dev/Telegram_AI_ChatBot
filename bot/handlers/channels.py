"""Channel post handler for channels where the bot is an administrator."""

from __future__ import annotations

import logging
import re

from aiogram import Bot, Router
from aiogram.enums import ChatMemberStatus
from aiogram.types import Message

from bot.handlers.common import BotDeps, process_ai_request, resolve_bot_identity
from bot.media import inspect_message_media
from bot.safety import redact_secrets

logger = logging.getLogger(__name__)
router = Router(name="channels")


@router.channel_post()
async def handle_channel_post(message: Message, bot: Bot, deps: BotDeps) -> None:
    """Handle channel_post updates where the bot is admin and addressed via @mention or /ask."""
    if not deps.config.bot.handle_channel_posts:
        return

    raw_text = (message.text or message.caption or "").strip()
    media = inspect_message_media(message)
    if not raw_text and media is None:
        return

    bot_id, bot_username = await resolve_bot_identity(bot, deps)

    addressed = False
    if bot_username and re.search(rf"@{re.escape(bot_username)}\b", raw_text, re.IGNORECASE):
        addressed = True
    elif raw_text.startswith(("/ask", "/ai", "/summarize", "/explain")):
        addressed = True

    if not addressed:
        return

    # Verify the bot is still an admin in the channel
    try:
        member = await bot.get_chat_member(chat_id=message.chat.id, user_id=bot_id)
        if member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
            return
    except Exception as exc:
        logger.debug(
            "Channel admin check failed for %s: %s",
            message.chat.id,
            redact_secrets(str(exc), deps.config.secrets.secret_values()),
        )
        return

    await deps.db.upsert_chat(message.chat.id, message.chat.type, message.chat.title)

    cleaned = raw_text
    if bot_username:
        cleaned = re.sub(rf"@{re.escape(bot_username)}\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^/(?:ask|ai|summarize|explain)\b", "", cleaned, flags=re.IGNORECASE).strip()

    if not cleaned and media is not None:
        cleaned = "Summarize or explain this post."

    # Attribute channel post quota to owner_telegram_id so channel admins can use it cleanly
    owner_id = deps.config.secrets.owner_telegram_id
    await process_ai_request(
        bot=bot,
        deps=deps,
        message=message,
        user_id=owner_id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        prompt_text=cleaned,
        media=media,
    )
