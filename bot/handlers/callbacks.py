"""Inline button callback handlers for captionless media actions and /mode selection."""

from __future__ import annotations

import html
from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.types import CallbackQuery

from bot.handlers.commands import VALID_MODES
from bot.handlers.common import BotDeps, process_ai_request
from bot.media import ExtractedMedia

router = Router(name="callbacks")

_ACTION_PROMPTS = {
    "summarize": "Summarize the attached file concisely with key takeaways.",
    "explain": "Explain what is in the attached file clearly and step by step.",
    "extract": "Extract all text, data, or key details accurately from the attached file.",
    "translate": "Translate the content of the attached file into clear English (and identify the source language).",
}


@router.callback_query(F.data.startswith("set_mode:"))
async def cb_set_mode(callback: CallbackQuery, deps: BotDeps) -> None:
    if not callback.from_user:
        return
    mode = (callback.data or "").split(":", 1)[1]
    if mode not in VALID_MODES:
        await callback.answer("Invalid mode.", show_alert=True)
        return
    await deps.db.upsert_user(
        user_id=callback.from_user.id,
        username=callback.from_user.username,
        first_name=callback.from_user.first_name,
        default_mode=deps.config.bot.default_mode,
    )
    await deps.db.set_user_mode(callback.from_user.id, mode)
    await callback.answer(f"Mode set to {mode}")
    if callback.message:
        await callback.message.edit_text(
            f"Mode updated to <b>{html.escape(mode)}</b>.",
            parse_mode=ParseMode.HTML,
        )


@router.callback_query(F.data.startswith("media_act:"))
async def cb_media_action(callback: CallbackQuery, bot: Bot, deps: BotDeps) -> None:
    if not callback.from_user or not callback.message:
        return
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await callback.answer("Invalid action.", show_alert=True)
        return

    _prefix, token, action = parts
    prompt = _ACTION_PROMPTS.get(action)
    if not prompt:
        await callback.answer("Unknown action.", show_alert=True)
        return

    pending = await deps.db.get_pending_media(
        token, ttl_sec=deps.config.media.pending_media_ttl_sec
    )
    if pending is None:
        await callback.answer("That file request expired. Please resend the file.", show_alert=True)
        return

    if int(pending["user_id"]) != callback.from_user.id:
        await callback.answer("Only the sender can pick an action for this file.", show_alert=True)
        return

    await deps.db.delete_pending_media(token)
    await callback.answer(f"Running: {action}...")

    try:
        await callback.message.edit_text(f"Working on it ({action})...")
    except Exception:
        pass

    media = ExtractedMedia(
        media_kind=str(pending["media_kind"]),
        file_id=str(pending["file_id"]),
        file_name=pending["file_name"],
        mime_type=pending["mime_type"],
        file_size=pending["file_size"],
    )

    await process_ai_request(
        bot=bot,
        deps=deps,
        message=callback.message,
        user_id=callback.from_user.id,
        chat_id=callback.message.chat.id,
        chat_type=callback.message.chat.type,
        prompt_text=prompt,
        media=media,
        allow_cache=False,
    )
