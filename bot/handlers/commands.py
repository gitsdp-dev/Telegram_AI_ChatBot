"""Public user slash commands: /start, /help, /reset, /imagine, /mode, /usage, /forgetme, /about."""

from __future__ import annotations

import html
from aiogram import Bot, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.handlers.common import BotDeps, process_ai_request

router = Router(name="commands")

VALID_MODES = ("balanced", "concise", "detailed", "coder", "tutor")


def _mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if m == current_mode else ''}{m.title()}",
            callback_data=f"set_mode:{m}",
        )
        for m in VALID_MODES
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[:3], buttons[3:]])


@router.message(Command("start"))
async def cmd_start(message: Message, deps: BotDeps) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    if await deps.db.is_user_blocked(user_id):
        return

    await deps.db.upsert_user(
        user_id=user_id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        default_mode=deps.config.bot.default_mode,
    )

    if message.chat.type == ChatType.PRIVATE:
        # Exact intro message ONLY in direct private chats
        await message.answer(deps.config.bot.intro_message)
        await deps.db.mark_intro_sent(user_id)
    else:
        # Never send intro banner in groups/channels
        await message.reply("Ready! Mention me or reply to my messages with your question.")


@router.message(Command("help"))
async def cmd_help(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    bot_tag = f"@{deps.bot_username}" if deps.bot_username else "me"
    text = (
        f"<b>{html.escape(deps.config.bot.brand_name)} — Help</b>\n\n"
        "<b>What I can do:</b>\n"
        "• Natural Q&amp;A, writing, rewriting, translation, brainstorming, study help\n"
        "• Coding &amp; debugging (sends long code cleanly as downloadable files)\n"
        "• Step-by-step math with rendered equation PNGs\n"
        "• Images, voice/audio, video/GIFs, PDF, DOCX, XLSX, CSV, code files, and ZIP archives (up to 20 MB)\n\n"
        "<b>Commands:</b>\n"
        "/mode — Switch style (balanced, concise, detailed, coder, tutor)\n"
        "/reset — Clear this chat's conversation memory\n"
        "/usage — View remaining free-tier quota &amp; your fair-use limits\n"
        "/imagine &lt;prompt&gt; — Image generation (free-tier status)\n"
        "/forgetme — Delete your stored user data &amp; private history\n"
        "/about — Bot info &amp; privacy details\n\n"
        f"In groups, mention {html.escape(bot_tag)} or reply to my message."
    )
    await message.reply(text, parse_mode=ParseMode.HTML)


@router.message(Command("reset"))
async def cmd_reset(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    await deps.db.clear_chat_memory(message.chat.id)
    await message.reply("Conversation memory cleared for this chat. Fresh start!")


@router.message(Command("mode"))
async def cmd_mode(message: Message, command: CommandObject, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    user_id = message.from_user.id
    user = await deps.db.upsert_user(
        user_id=user_id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        default_mode=deps.config.bot.default_mode,
    )
    arg = (command.args or "").strip().lower()
    if not arg:
        await message.reply(
            f"Current mode: <b>{html.escape(str(user['mode']))}</b>\nChoose a mode:",
            parse_mode=ParseMode.HTML,
            reply_markup=_mode_keyboard(str(user["mode"])),
        )
        return
    if arg not in VALID_MODES:
        await message.reply(
            f"Unknown mode <code>{html.escape(arg)}</code>. Valid options: {', '.join(VALID_MODES)}",
            parse_mode=ParseMode.HTML,
        )
        return
    await deps.db.set_user_mode(user_id, arg)
    await message.reply(f"Mode updated to <b>{html.escape(arg)}</b>.", parse_mode=ParseMode.HTML)


@router.message(Command("imagine"))
async def cmd_imagine(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    if not deps.config.features.image_generation.enabled:
        await message.reply(deps.config.features.image_generation.disabled_message)
        return
    prompt = (command.args or "").strip()
    if not prompt:
        await message.reply("Usage: /imagine <description of image>")
        return
    await process_ai_request(
        bot=bot,
        deps=deps,
        message=message,
        user_id=message.from_user.id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        prompt_text=f"/imagine {prompt}",
        allow_cache=False,
    )


@router.message(Command("usage"))
async def cmd_usage(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    user_id = message.from_user.id
    fu = await deps.quota.check_user_fair_use(user_id)
    models = await deps.quota.get_quota_summary()
    reset_delta = deps.quota.time_until_pt_reset()
    hours, rem = divmod(int(reset_delta.total_seconds()), 3600)
    mins = rem // 60

    lines = [
        "<b>Free-Tier Quota &amp; Fair-Use Status</b>",
        f"• Daily reset (midnight PT): in <b>{hours}h {mins}m</b>",
    ]
    if fu.reason == "owner_exempt":
        lines.append("• Your fair-use limit: <b>Owner (exempt)</b>")
    else:
        lines.append(
            f"• Your fair-use: <b>{fu.hourly_used}/{fu.hourly_cap}</b> this hour | "
            f"<b>{fu.daily_used}/{fu.daily_cap}</b> today"
        )
    lines.append("\n<b>Shared Free-Tier Model Budgets (85% safety cap):</b>")
    for m in models:
        lines.append(
            f"• <code>{html.escape(str(m['model']))}</code>: "
            f"{m['remaining_rpd']} left ({m['used_rpd']}/{m['cap_rpd']} safe daily cap)"
        )
    await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("forgetme"))
async def cmd_forgetme(message: Message, deps: BotDeps) -> None:
    if not message.from_user:
        return
    await deps.db.forget_user(message.from_user.id)
    await message.reply(
        "Done. I have deleted your user profile, preferences, and private conversation history."
    )


@router.message(Command("about"))
async def cmd_about(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    text = (
        f"<b>{html.escape(deps.config.bot.brand_name)}</b>\n\n"
        f"Created for <b>CodeCrafters_org</b> (owner: {html.escape(deps.config.bot.owner_display_name)}).\n"
        "• Powered strictly by the <b>Google Gemini API Free Tier</b> with built-in quota protection.\n"
        "• Runs on the official Telegram Bot API.\n"
        "• Stores only the recent conversation turns needed for memory; use /reset or /forgetme anytime.\n"
        "• Note: Google's free tier may review prompts for product improvement — avoid sharing sensitive secrets."
    )
    await message.reply(text, parse_mode=ParseMode.HTML)
