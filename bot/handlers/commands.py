"""Public user slash commands: /start, /ask, /summarize, /explain, /translate, /rewrite, /code, /mode, /reset, /usage, /help, /imagine, /forgetme, /about."""

from __future__ import annotations

import asyncio
import html
from dataclasses import dataclass

from aiogram import Bot, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.handlers.common import BotDeps, process_ai_request
from bot.media import inspect_message_media

router = Router(name="commands")

VALID_MODES = ("balanced", "concise", "detailed", "coder", "tutor")


@dataclass(frozen=True)
class _ShortcutSpec:
    instruction: str
    usage_hint: str
    mode_override: str | None = None


_SHORTCUT_SPECS: dict[str, _ShortcutSpec] = {
    "ask": _ShortcutSpec(
        instruction="",
        usage_hint="Ask me anything! Example: <code>/ask Why is the sky blue?</code>",
    ),
    "summarize": _ShortcutSpec(
        instruction="Summarize the following concisely with clear bullet points and key takeaways:",
        usage_hint="Reply to any message or file with <code>/summarize</code>, or type <code>/summarize &lt;text&gt;</code>.",
    ),
    "explain": _ShortcutSpec(
        instruction="Explain the following clearly, step by step, in simple terms:",
        usage_hint="Reply to any message with <code>/explain</code>, or type <code>/explain &lt;topic or code&gt;</code>.",
    ),
    "translate": _ShortcutSpec(
        instruction="Translate the following naturally (into clear English unless a target language is specified, and mention the source language):",
        usage_hint="Reply to any message with <code>/translate</code>, or type <code>/translate Spanish: Hello!</code>.",
    ),
    "rewrite": _ShortcutSpec(
        instruction="Rewrite and polish the following for clarity, grammar, and natural flow while preserving its meaning:",
        usage_hint="Reply to a message with <code>/rewrite</code>, or type <code>/rewrite &lt;text&gt;</code>.",
    ),
    "code": _ShortcutSpec(
        instruction="",
        usage_hint="Reply to code with <code>/code</code>, or describe what you need: <code>/code binary search in Python</code>.",
        mode_override="coder",
    ),
}


def build_mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=f"{'✅ ' if m == current_mode else ''}{m.title()}",
            callback_data=f"set_mode:{m}",
        )
        for m in VALID_MODES
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[:3], buttons[3:]])


def build_start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💡 Try a Demo", callback_data="ui:try_demo"),
                InlineKeyboardButton(text="🎨 Style (/mode)", callback_data="ui:mode"),
            ],
            [
                InlineKeyboardButton(text="📊 My Usage", callback_data="ui:usage"),
                InlineKeyboardButton(text="❓ Help & Commands", callback_data="ui:help"),
            ],
        ]
    )


def build_help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎨 Switch Mode", callback_data="ui:mode"),
                InlineKeyboardButton(text="📊 Check Usage", callback_data="ui:usage"),
            ],
            [
                InlineKeyboardButton(text="🧹 Clear Memory", callback_data="ui:reset"),
                InlineKeyboardButton(text="💡 Try a Demo", callback_data="ui:try_demo"),
            ],
        ]
    )


def build_help_text(deps: BotDeps) -> str:
    bot_tag = f"@{deps.bot_username}" if deps.bot_username else "me"
    return (
        f"<b>{html.escape(deps.config.bot.brand_name)} — Guide</b>\n\n"
        "<b>Just chat naturally</b> — send any question, photo, voice note, video, PDF, DOCX, XLSX, code file, or ZIP (up to 20 MB).\n\n"
        "<b>Quick Shortcuts</b> (work directly or by replying to any message!):\n"
        "• /ask &lt;question&gt; — Ask anything (great in groups too)\n"
        "• /summarize — Bullet-point summary of text or a replied message\n"
        "• /explain — Simple, clear breakdown of a topic or code\n"
        "• /translate — Translate text or a replied message\n"
        "• /rewrite — Polish grammar, tone, and clarity\n"
        "• /code — Write, debug, or review code\n\n"
        "<b>Settings &amp; Controls:</b>\n"
        "• /mode — Switch personality (Balanced, Concise, Detailed, Coder, Tutor)\n"
        "• /reset — Clear this chat's memory for a fresh start\n"
        "• /usage — View your usage &amp; free-tier quota\n"
        "• /forgetme — Delete your stored user data &amp; private history\n"
        "• /about — Bot info &amp; privacy details\n\n"
        f"<i>Tip: In groups, mention {html.escape(bot_tag)}, reply to me, or use /ask.</i>"
    )


async def build_usage_text(deps: BotDeps, user_id: int) -> str:
    fu, models = await asyncio.gather(
        deps.quota.check_user_fair_use(user_id),
        deps.quota.get_quota_summary(),
    )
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
    return "\n".join(lines)


@router.message(Command("start"))
async def cmd_start(message: Message, deps: BotDeps) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    user_row = await deps.db.upsert_user(
        user_id=user_id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        default_mode=deps.config.bot.default_mode,
    )
    if int(user_row.get("is_blocked", 0)):
        return

    if message.chat.type == ChatType.PRIVATE:
        # Exact intro message ONLY in direct private chats
        await message.answer(
            deps.config.bot.intro_message,
            reply_markup=build_start_keyboard(),
        )
        await deps.db.mark_intro_sent(user_id)
    else:
        # Never send intro banner in groups/channels
        await message.reply("Ready! Mention me, reply to my messages, or use /ask <question>.")


@router.message(Command("help"))
async def cmd_help(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    await message.reply(
        build_help_text(deps),
        parse_mode=ParseMode.HTML,
        reply_markup=build_help_keyboard(),
    )


@router.message(Command("reset"))
async def cmd_reset(message: Message, deps: BotDeps) -> None:
    if not message.from_user or await deps.db.is_user_blocked(message.from_user.id):
        return
    await deps.db.clear_chat_memory(message.chat.id)
    await message.reply("Conversation memory cleared for this chat. Fresh start!")


@router.message(Command("mode"))
async def cmd_mode(message: Message, command: CommandObject, deps: BotDeps) -> None:
    if not message.from_user:
        return
    user_id = message.from_user.id
    user = await deps.db.upsert_user(
        user_id=user_id,
        username=message.from_user.username,
        first_name=message.from_user.first_name,
        default_mode=deps.config.bot.default_mode,
    )
    if int(user.get("is_blocked", 0)):
        return
    arg = (command.args or "").strip().lower()
    if not arg:
        await message.reply(
            f"Current style: <b>{html.escape(str(user['mode']).title())}</b>\nChoose a reply style:",
            parse_mode=ParseMode.HTML,
            reply_markup=build_mode_keyboard(str(user["mode"])),
        )
        return
    if arg not in VALID_MODES:
        await message.reply(
            f"Unknown mode <code>{html.escape(arg)}</code>. Valid options: {', '.join(VALID_MODES)}",
            parse_mode=ParseMode.HTML,
        )
        return
    await deps.db.set_user_mode(user_id, arg)
    await message.reply(f"Mode updated to <b>{html.escape(arg.title())}</b>.", parse_mode=ParseMode.HTML)


async def _handle_shortcut_command(
    message: Message,
    command: CommandObject,
    bot: Bot,
    deps: BotDeps,
    spec: _ShortcutSpec,
) -> None:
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
        deps.db.upsert_chat(
            message.chat.id,
            message.chat.type,
            message.chat.full_name if message.chat.type == ChatType.PRIVATE else message.chat.title,
        ),
    )
    if int(user_row.get("is_blocked", 0)):
        return

    arg = (command.args or "").strip()
    media = inspect_message_media(message)
    replied_text = ""
    if message.reply_to_message:
        replied_text = (
            message.reply_to_message.text or message.reply_to_message.caption or ""
        ).strip()
        if media is None:
            media = inspect_message_media(message.reply_to_message)

    if not arg and not replied_text and media is None:
        await message.reply(spec.usage_hint, parse_mode=ParseMode.HTML)
        return

    prompt_parts: list[str] = []
    if spec.instruction:
        prompt_parts.append(spec.instruction)
    if arg:
        prompt_parts.append(arg)
    prompt_text = "\n\n".join(prompt_parts) if prompt_parts else "Please help with this."

    await process_ai_request(
        bot=bot,
        deps=deps,
        message=message,
        user_id=user_id,
        chat_id=message.chat.id,
        chat_type=message.chat.type,
        prompt_text=prompt_text,
        media=media,
        extra_context=f"[Target message]\n{replied_text}" if replied_text else "",
        allow_cache=False,
        user_row=user_row,
        chat_row=chat_row,
        mode_override=spec.mode_override,
    )


@router.message(Command("ask"))
async def cmd_ask(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["ask"])


@router.message(Command("summarize"))
async def cmd_summarize(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["summarize"])


@router.message(Command("explain"))
async def cmd_explain(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["explain"])


@router.message(Command("translate"))
async def cmd_translate(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["translate"])


@router.message(Command("rewrite"))
async def cmd_rewrite(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["rewrite"])


@router.message(Command("code"))
async def cmd_code(message: Message, command: CommandObject, bot: Bot, deps: BotDeps) -> None:
    await _handle_shortcut_command(message, command, bot, deps, _SHORTCUT_SPECS["code"])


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
    text = await build_usage_text(deps, message.from_user.id)
    await message.reply(text, parse_mode=ParseMode.HTML)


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
