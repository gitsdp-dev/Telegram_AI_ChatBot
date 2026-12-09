"""Owner-only administration commands: /stats, /block, /allow, /pause, /share."""

from __future__ import annotations

import html
from aiogram import Router
from aiogram.enums import ParseMode
from aiogram.filters import BaseFilter, Command, CommandObject
from aiogram.types import Message

from bot.handlers.common import BotDeps

router = Router(name="owner")


class IsOwnerFilter(BaseFilter):
    async def __call__(self, message: Message, deps: BotDeps) -> bool:
        return bool(
            message.from_user
            and message.from_user.id == deps.config.secrets.owner_telegram_id
        )


router.message.filter(IsOwnerFilter())


@router.message(Command("stats"))
async def cmd_stats(message: Message, deps: BotDeps) -> None:
    pt_date = deps.quota.current_pt_date()
    stats = await deps.db.get_global_stats(pt_date)
    lines = [
        f"<b>Bot Stats ({html.escape(pt_date)} PT)</b>",
        f"• Users: <b>{stats['total_users']}</b> (blocked: {stats['blocked_users']})",
        f"• Chats tracked: <b>{stats['total_chats']}</b>",
        f"• Stored turns: <b>{stats['total_turns']}</b>",
        "\n<b>Today's Model Usage:</b>",
    ]
    if not stats["today_models"]:
        lines.append("• No requests recorded today yet.")
    else:
        for row in stats["today_models"]:
            lines.append(
                f"• <code>{html.escape(str(row['model']))}</code>: "
                f"{row['requests']} reqs, {row['tokens']} tokens"
            )
    await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)


@router.message(Command("block"))
async def cmd_block(message: Message, command: CommandObject, deps: BotDeps) -> None:
    arg = (command.args or "").strip()
    if not arg:
        await message.reply("Usage: /block <user_id>")
        return
    try:
        target_id = int(arg)
    except ValueError:
        await message.reply("User ID must be numeric.")
        return
    if target_id == deps.config.secrets.owner_telegram_id:
        await message.reply("Cannot block the owner.")
        return
    await deps.db.set_user_blocked(target_id, True)
    await message.reply(f"Blocked user <code>{target_id}</code>.", parse_mode=ParseMode.HTML)


@router.message(Command("allow"))
async def cmd_allow(message: Message, command: CommandObject, deps: BotDeps) -> None:
    arg = (command.args or "").strip()
    if not arg:
        await message.reply("Usage: /allow <user_id>")
        return
    try:
        target_id = int(arg)
    except ValueError:
        await message.reply("User ID must be numeric.")
        return
    await deps.db.set_user_blocked(target_id, False)
    await message.reply(f"Allowed (unblocked) user <code>{target_id}</code>.", parse_mode=ParseMode.HTML)


@router.message(Command("pause"))
async def cmd_pause(message: Message, command: CommandObject, deps: BotDeps) -> None:
    arg = (command.args or "").strip()
    if arg:
        try:
            target_chat = int(arg)
        except ValueError:
            await message.reply("Chat ID must be numeric (e.g., -1001234567890).")
            return
    else:
        target_chat = message.chat.id
    paused = await deps.db.toggle_chat_paused(target_chat)
    state = "paused" if paused else "resumed"
    await message.reply(
        f"Chat <code>{target_chat}</code> is now <b>{state}</b>.",
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("share"))
async def cmd_share(message: Message, deps: BotDeps) -> None:
    username = deps.bot_username or "your_bot_username"
    bot_link = f"https://t.me/{username}"
    bio_line = f"AI Companion (@{username}) — ask CodeCrafters_org's Side Companion anything 24/7"
    text = (
        "<b>Share Your Bot</b>\n\n"
        f"<b>Direct Link:</b> {html.escape(bot_link)}\n\n"
        "<b>Ready-to-paste Telegram Bio:</b>\n"
        f"<code>{html.escape(bio_line)}</code>"
    )
    await message.reply(text, parse_mode=ParseMode.HTML)
