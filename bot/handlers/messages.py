"""Direct chat and group/supergroup message handlers with strict intro & mention rules."""

from __future__ import annotations

import asyncio
import re
import secrets

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.handlers.common import BotDeps, process_ai_request, resolve_bot_identity
from bot.media import inspect_message_media

router = Router(name="messages")


def _captionless_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📝 Summarize", callback_data=f"media_act:{token}:summarize"),
                InlineKeyboardButton(text="💡 Explain", callback_data=f"media_act:{token}:explain"),
            ],
            [
                InlineKeyboardButton(text="🔤 Extract text", callback_data=f"media_act:{token}:extract"),
                InlineKeyboardButton(text="🌐 Translate", callback_data=f"media_act:{token}:translate"),
            ],
        ]
    )


def _is_group_addressed(message: Message, bot_id: int, bot_username: str) -> bool:
    text = (message.text or message.caption or "").strip()
    if bot_username and re.search(rf"@{re.escape(bot_username)}\b", text, re.IGNORECASE):
        return True
    if (
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    ):
        return True
    return False


def _strip_bot_mention(text: str, bot_username: str) -> str:
    if not bot_username:
        return text.strip()
    cleaned = re.sub(rf"@{re.escape(bot_username)}\b", "", text, flags=re.IGNORECASE)
    return " ".join(cleaned.split()).strip()


@router.message(F.chat.type == ChatType.PRIVATE)
async def handle_private_message(message: Message, bot: Bot, deps: BotDeps) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    user_id = message.from_user.id
    user_row, chat_row = await asyncio.gather(
        deps.db.upsert_user(
            user_id=user_id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            default_mode=deps.config.bot.default_mode,
        ),
        deps.db.upsert_chat(message.chat.id, message.chat.type, message.chat.full_name),
    )
    if int(user_row.get("is_blocked", 0)):
        return

    # Exact intro message on user's first direct message if /start wasn't used
    if not int(user_row.get("intro_sent", 0)):
        await message.answer(deps.config.bot.intro_message)
        await deps.db.mark_intro_sent(user_id)

    media = inspect_message_media(message)
    raw_text = (message.text or message.caption or "").strip()

    # Include replied-to text context if user replies to an earlier message
    extra_ctx = ""
    if message.reply_to_message:
        replied_text = (
            message.reply_to_message.text or message.reply_to_message.caption or ""
        ).strip()
        if replied_text:
            extra_ctx = f"[Replying to message]\n{replied_text}"

    if media is not None and not raw_text:
        max_bytes = deps.config.media.telegram_max_download_bytes
        if media.file_size is not None and media.file_size > max_bytes:
            mb = media.file_size / (1024 * 1024)
            await message.reply(
                f"This file is {mb:.1f} MB, which exceeds Telegram's 20 MB bot download limit. "
                "Please send a smaller file."
            )
            return
        token = secrets.token_urlsafe(8)
        await deps.db.save_pending_media(
            token=token,
            chat_id=message.chat.id,
            user_id=user_id,
            file_id=media.file_id,
            media_kind=media.media_kind,
            file_name=media.file_name,
            mime_type=media.mime_type,
            file_size=media.file_size,
        )
        await message.reply(
            "Got your file! What would you like me to do with it?",
            reply_markup=_captionless_keyboard(token),
        )
        return

    if not raw_text and media is None:
        return

    await process_ai_request(
        bot=bot,
        deps=deps,
        message=message,
        user_id=user_id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        prompt_text=raw_text,
        media=media,
        extra_context=extra_ctx,
        user_row=user_row,
        chat_row=chat_row,
    )


@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def handle_group_message(message: Message, bot: Bot, deps: BotDeps) -> None:
    if not message.from_user or message.from_user.is_bot:
        return

    # Skip automatic channel-post forwards in discussion groups unless explicitly replying/mentioning
    is_auto_forward = bool(getattr(message, "is_automatic_forward", False))
    if is_auto_forward:
        return

    bot_id, bot_username = await resolve_bot_identity(bot, deps)
    raw_text = (message.text or message.caption or "").strip()

    # Check if replying to an automatic channel forward in a discussion group
    is_channel_comment = bool(
        deps.config.bot.handle_channel_comments
        and message.reply_to_message
        and getattr(message.reply_to_message, "is_automatic_forward", False)
        and bot_username
        and re.search(rf"@{re.escape(bot_username)}\b", raw_text, re.IGNORECASE)
    )

    if not _is_group_addressed(message, bot_id, bot_username) and not is_channel_comment:
        return

    user_id = message.from_user.id
    user_row, chat_row = await asyncio.gather(
        deps.db.upsert_user(
            user_id=user_id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            default_mode=deps.config.bot.default_mode,
        ),
        deps.db.upsert_chat(message.chat.id, message.chat.type, message.chat.title),
    )
    if int(user_row.get("is_blocked", 0)):
        return

    media = inspect_message_media(message)
    cleaned_prompt = _strip_bot_mention(raw_text, bot_username)

    extra_ctx = ""
    if message.reply_to_message and (
        not message.reply_to_message.from_user
        or message.reply_to_message.from_user.id != bot_id
    ):
        replied_text = (
            message.reply_to_message.text or message.reply_to_message.caption or ""
        ).strip()
        if replied_text:
            extra_ctx = f"[Context from replied message]\n{replied_text}"

    if media is not None and not cleaned_prompt:
        max_bytes = deps.config.media.telegram_max_download_bytes
        if media.file_size is not None and media.file_size > max_bytes:
            mb = media.file_size / (1024 * 1024)
            await message.reply(
                f"This file is {mb:.1f} MB, which exceeds Telegram's 20 MB bot download limit."
            )
            return
        token = secrets.token_urlsafe(8)
        await deps.db.save_pending_media(
            token=token,
            chat_id=message.chat.id,
            user_id=user_id,
            file_id=media.file_id,
            media_kind=media.media_kind,
            file_name=media.file_name,
            mime_type=media.mime_type,
            file_size=media.file_size,
        )
        await message.reply(
            "What would you like me to do with this file?",
            reply_markup=_captionless_keyboard(token),
        )
        return

    if not cleaned_prompt and media is None:
        cleaned_prompt = "Hello! How can I help?"

    await process_ai_request(
        bot=bot,
        deps=deps,
        message=message,
        user_id=user_id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        prompt_text=cleaned_prompt,
        media=media,
        extra_context=extra_ctx,
        user_row=user_row,
        chat_row=chat_row,
    )
