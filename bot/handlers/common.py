"""Shared request context, streaming reply pipeline, math/code delivery, and escalation."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import time
from dataclasses import dataclass
from typing import Any

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, Message
from google.genai import types

from bot.config import AppConfig
from bot.db import Database
from bot.formatting import (
    extract_large_code_attachments,
    markdown_to_telegram_html,
    split_telegram_message,
)
from bot.gemini_client import AllModelsExhaustedError, GeminiClient
from bot.math_render import convert_latex_in_markdown, render_equations_to_pngs
from bot.media import (
    ExtractedMedia,
    FileTooLargeError,
    PreparedMediaPayload,
    UnsafeArchiveError,
    cleanup_media_payload,
    download_and_prepare_media,
)
from bot.memory import MemoryManager
from bot.quota import QuotaGuard
from bot.router import SmartRouter
from bot.safety import build_system_prompt, needs_owner_attention, redact_secrets

logger = logging.getLogger(__name__)


@dataclass
class BotDeps:
    config: AppConfig
    db: Database
    quota: QuotaGuard
    router: SmartRouter
    gemini: GeminiClient
    memory: MemoryManager
    bot_username: str = ""
    bot_id: int = 0
    serverless_mode: bool = False


async def resolve_bot_identity(bot: Bot, deps: BotDeps) -> tuple[int, str]:
    """Return cached (bot_id, bot_username) without repeating bot.me() HTTP calls."""
    if not deps.bot_id:
        deps.bot_id = bot.id
    if not deps.bot_username:
        me = await bot.me()
        deps.bot_id = me.id
        deps.bot_username = me.username or ""
    return deps.bot_id, deps.bot_username


_LOADING_FRAMES_TEXT = (
    "✨ <b>Thinking</b> ●○○",
    "✨ <b>Thinking</b> ○●○",
    "✨ <b>Thinking</b> ○○●",
)
_LOADING_FRAMES_MEDIA = (
    "✨ <b>Analyzing</b> ●○○",
    "✨ <b>Analyzing</b> ○●○",
    "✨ <b>Analyzing</b> ○○●",
)


async def _send_initial_loading(
    bot: Bot,
    chat_id: int,
    *,
    text: str,
    reply_to_message_id: int | None,
) -> Message | None:
    """Show typing indicator and initial animated loading bubble concurrently."""
    async def _typing() -> None:
        with contextlib.suppress(Exception):
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    async def _send_bubble() -> Message | None:
        try:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_to_message_id=reply_to_message_id,
                disable_web_page_preview=True,
            )
        except Exception:
            return None

    _, msg = await asyncio.gather(_typing(), _send_bubble())
    return msg


async def _animate_loading_loop(
    bot: Bot,
    chat_id: int,
    status_msg: Message,
    frames: tuple[str, ...],
    stop_event: asyncio.Event,
) -> None:
    """Animate loading dots while waiting for the model, avoiding flood limits."""
    idx = 0
    last_typing = time.monotonic()
    interval = 0.85
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break

        idx = (idx + 1) % len(frames)
        try:
            await status_msg.edit_text(
                frames[idx],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramRetryAfter as ra:
            # Respect Telegram flood wait cleanly
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(ra.retry_after) + 0.2)
                break
            except asyncio.TimeoutError:
                pass
        except TelegramBadRequest:
            break
        except Exception:
            break

        now = time.monotonic()
        if (now - last_typing) >= 4.0 and not stop_event.is_set():
            last_typing = now
            with contextlib.suppress(Exception):
                await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)


async def _reply_or_edit_status(
    message: Message,
    status_msg: Message | None,
    text: str,
) -> None:
    if status_msg is not None:
        try:
            await status_msg.edit_text(text, disable_web_page_preview=True)
            return
        except Exception:
            pass
    await message.reply(text)


async def safe_send_html(
    bot: Bot,
    chat_id: int,
    html_text: str,
    *,
    reply_to_message_id: int | None = None,
    plain_fallback: str | None = None,
) -> Message | None:
    """Send HTML message with automatic plain-text fallback on Telegram parse errors."""
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=html_text,
            parse_mode=ParseMode.HTML,
            reply_to_message_id=reply_to_message_id,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        fallback = plain_fallback if plain_fallback is not None else html_text
        return await bot.send_message(
            chat_id=chat_id,
            text=fallback[:4096],
            reply_to_message_id=reply_to_message_id,
            disable_web_page_preview=True,
        )


async def send_formatted_response(
    *,
    bot: Bot,
    chat_id: int,
    deps: BotDeps,
    raw_markdown: str,
    status_message: Message | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    """Sanitize secrets, split code files, format HTML, split at 4096, and send math PNGs."""
    secrets = deps.config.secrets.secret_values()
    safe_md = redact_secrets(raw_markdown, secrets)

    shortened_md, code_files = extract_large_code_attachments(
        safe_md, threshold_chars=deps.config.bot.code_file_threshold_chars
    )

    html_body = markdown_to_telegram_html(shortened_md)
    plain_body = convert_latex_in_markdown(shortened_md)
    chunks = split_telegram_message(
        html_body, max_len=deps.config.bot.max_telegram_message_chars
    )
    plain_chunks = split_telegram_message(
        plain_body, max_len=deps.config.bot.max_telegram_message_chars
    )

    first_chunk = chunks[0]
    first_plain = plain_chunks[0] if plain_chunks else shortened_md

    if status_message is not None:
        try:
            await status_message.edit_text(
                first_chunk,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                try:
                    await status_message.edit_text(
                        first_plain[:4096],
                        disable_web_page_preview=True,
                    )
                except Exception:
                    await safe_send_html(
                        bot,
                        chat_id,
                        first_chunk,
                        reply_to_message_id=reply_to_message_id,
                        plain_fallback=first_plain,
                    )
    else:
        await safe_send_html(
            bot,
            chat_id,
            first_chunk,
            reply_to_message_id=reply_to_message_id,
            plain_fallback=first_plain,
        )

    for idx, chunk in enumerate(chunks[1:], start=1):
        plain = plain_chunks[idx] if idx < len(plain_chunks) else chunk
        await safe_send_html(bot, chat_id, chunk, plain_fallback=plain)

    # Send large code blocks as downloadable files
    for cf in code_files:
        safe_bytes = redact_secrets(cf.content.decode("utf-8", errors="replace"), secrets).encode("utf-8")
        doc = BufferedInputFile(safe_bytes, filename=cf.filename)
        await bot.send_document(
            chat_id=chat_id,
            document=doc,
            reply_to_message_id=reply_to_message_id,
        )

    # Render display LaTeX equations as a crisp equation card PNG if enabled
    if deps.config.features.math_png_rendering:
        pngs = await render_equations_to_pngs(
            safe_md, max_equations=deps.config.features.max_math_images_per_reply
        )
        for idx, (_expr, png_bytes) in enumerate(pngs, start=1):
            photo = BufferedInputFile(png_bytes, filename=f"equations_{idx}.png")
            caption = "Equations" if len(pngs) == 1 else f"Equation {idx}"
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo,
                caption=caption,
            )


async def notify_owner_escalation(
    *,
    bot: Bot,
    deps: BotDeps,
    source_message: Message,
    category: str,
    prompt_text: str,
) -> None:
    """Forward a concise summary (who, where, what) to the owner's private chat."""
    owner_id = deps.config.secrets.owner_telegram_id
    if not owner_id:
        return

    user = source_message.from_user
    who = (
        f"{user.full_name} (@{user.username}, id={user.id})"
        if user and user.username
        else (f"{user.full_name} (id={user.id})" if user else "Unknown sender")
    )
    chat = source_message.chat
    where = (
        "Direct Message"
        if chat.type == "private"
        else f"{chat.type}: {chat.title or chat.id} (id={chat.id})"
    )
    snippet = redact_secrets(prompt_text.strip()[:500], deps.config.secrets.secret_values())
    alert = (
        f"<b>Owner Inbox ({html.escape(category)})</b>\n"
        f"<b>Who:</b> {html.escape(who)}\n"
        f"<b>Where:</b> {html.escape(where)}\n"
        f"<b>What:</b> {html.escape(snippet)}"
    )
    try:
        await bot.send_message(chat_id=owner_id, text=alert, parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.warning(
            "Failed to forward owner escalation: %s",
            redact_secrets(str(exc), deps.config.secrets.secret_values()),
        )


async def process_ai_request(
    *,
    bot: Bot,
    deps: BotDeps,
    message: Message,
    user_id: int,
    chat_id: int,
    chat_type: str,
    prompt_text: str,
    media: ExtractedMedia | None = None,
    extra_context: str = "",
    allow_cache: bool = True,
    user_row: dict[str, Any] | None = None,
    chat_row: dict[str, Any] | None = None,
    mode_override: str | None = None,
) -> None:
    """End-to-end pipeline: moderation, fair-use, escalation, routing, streaming, memory."""
    if user_row is not None and chat_row is not None:
        blocked = bool(user_row.get("is_blocked", 0))
        paused = bool(chat_row.get("is_paused", 0))
        known_summary: str | None = str(chat_row.get("summary") or "")
    else:
        blocked, paused, fetched_user = await asyncio.gather(
            deps.db.is_user_blocked(user_id),
            deps.db.is_chat_paused(chat_id),
            deps.db.get_user(user_id),
        )
        user_row = fetched_user
        known_summary = None

    if blocked:
        return
    if paused and user_id != deps.config.secrets.owner_telegram_id:
        return

    mode = mode_override or (str(user_row["mode"]) if user_row else deps.config.bot.default_mode)

    # Owner escalation check (never agree to payments/meetings/personal disclosures)
    if user_id != deps.config.secrets.owner_telegram_id:
        esc = needs_owner_attention(
            prompt_text, owner_name=deps.config.bot.owner_display_name
        )
        if esc.escalate:
            await message.reply(f"I'll pass this to {deps.config.bot.owner_display_name}")
            await notify_owner_escalation(
                bot=bot,
                deps=deps,
                source_message=message,
                category=esc.category,
                prompt_text=prompt_text,
            )
            return

    cache_eligible = allow_cache and media is None and not extra_context and mode_override is None
    reply_target_id = message.message_id if chat_type != "private" else None
    loading_frames = _LOADING_FRAMES_MEDIA if media is not None else _LOADING_FRAMES_TEXT

    async def _no_cache() -> tuple[str, str] | None:
        return None

    # Show animated loading bubble IMMEDIATELY in parallel with DB/router lookups
    fu, (summary, history_contents), plan, cached, status_msg = await asyncio.gather(
        deps.quota.check_user_fair_use(user_id),
        deps.memory.get_context(chat_id, known_summary=known_summary),
        deps.router.route(
            text=prompt_text,
            mode=mode,
            media_kind=media.media_kind if media else None,
            has_document=bool(media and media.media_kind == "document"),
        ),
        deps.router.get_cached(prompt=prompt_text, mode=mode) if cache_eligible else _no_cache(),
        _send_initial_loading(
            bot,
            chat_id,
            text=loading_frames[0],
            reply_to_message_id=reply_target_id,
        ),
    )
    if not fu.allowed:
        await _reply_or_edit_status(
            message,
            status_msg,
            f"You've reached your fair-use limit ({fu.reason}) so everyone can share the free tier. "
            "Please try again later.",
        )
        return

    if plan.is_image_gen:
        if not deps.config.features.image_generation.enabled or not plan.candidates:
            await _reply_or_edit_status(
                message,
                status_msg,
                deps.config.features.image_generation.disabled_message,
            )
            return

    if not plan.candidates:
        await _reply_or_edit_status(
            message,
            status_msg,
            deps.config.zero_cost.limit_reached_message,
        )
        return

    # Use short-TTL prompt cache only for stateless text-only prompts
    if cached is not None and not history_contents:
        _cached_model, cached_text = cached
        await send_formatted_response(
            bot=bot,
            chat_id=chat_id,
            deps=deps,
            raw_markdown=cached_text,
            status_message=status_msg,
            reply_to_message_id=reply_target_id,
        )
        await asyncio.gather(
            deps.quota.record_user_usage(user_id),
            deps.memory.record_exchange(
                chat_id=chat_id,
                user_id=user_id,
                user_text=prompt_text,
                model_text=cached_text,
                known_turn_count=0,
            ),
        )
        return

    # Animate the loading bubble while downloading media & generating AI response
    media_payload: PreparedMediaPayload | None = None
    stop_anim = asyncio.Event()
    anim_task: asyncio.Task[None] | None = (
        asyncio.create_task(_animate_loading_loop(bot, chat_id, status_msg, loading_frames, stop_anim))
        if status_msg is not None
        else None
    )
    anim_stopped = anim_task is None

    async def _stop_loading_anim() -> None:
        nonlocal anim_stopped
        if anim_stopped:
            return
        anim_stopped = True
        stop_anim.set()
        if anim_task is not None and not anim_task.done():
            anim_task.cancel()
        if anim_task is not None:
            with contextlib.suppress(BaseException):
                await anim_task

    try:
        if media is not None:
            try:
                media_payload = await download_and_prepare_media(
                    bot=bot,
                    gemini=deps.gemini,
                    config=deps.config,
                    media=media,
                )
            except FileTooLargeError as exc:
                await _stop_loading_anim()
                await _reply_or_edit_status(message, status_msg, str(exc))
                return
            except UnsafeArchiveError as exc:
                await _stop_loading_anim()
                await _reply_or_edit_status(message, status_msg, f"Could not open that ZIP archive safely: {exc}")
                return
            except ValueError as exc:
                await _stop_loading_anim()
                await _reply_or_edit_status(message, status_msg, str(exc))
                return

        # Build current user turn parts
        user_parts: list[Any] = []
        if media_payload and media_payload.parts:
            user_parts.extend(media_payload.parts)

        combined_text_sections = []
        if extra_context:
            combined_text_sections.append(extra_context)
        if media_payload and media_payload.extracted_text:
            combined_text_sections.append(media_payload.extracted_text)
        if prompt_text.strip():
            combined_text_sections.append(prompt_text.strip())

        full_user_prompt = "\n\n".join(combined_text_sections) or "Please help with the attached file."
        user_parts.append(types.Part.from_text(text=full_user_prompt))

        contents = [*history_contents, types.Content(role="user", parts=user_parts)]
        system_prompt = build_system_prompt(
            brand_name=deps.config.bot.brand_name,
            owner_name=deps.config.bot.owner_display_name,
            mode=mode,
            summary=summary,
        )

        # Streaming progressive edits throttled to respect Telegram limits
        last_edit_ts = 0.0
        last_edit_len = 0
        has_stream_preview = False
        edit_interval = deps.config.bot.stream_edit_interval_sec
        min_delta = deps.config.bot.stream_min_delta_chars
        secrets = deps.config.secrets.secret_values()

        async def _on_chunk(accumulated: str) -> None:
            nonlocal status_msg, last_edit_ts, last_edit_len, has_stream_preview
            acc_len = len(accumulated)
            if not has_stream_preview:
                if acc_len < 30:
                    return
                await _stop_loading_anim()
                has_stream_preview = True
            else:
                now = time.monotonic()
                if (now - last_edit_ts) < edit_interval or (acc_len - last_edit_len) < min_delta:
                    return

            now = time.monotonic()
            clean_preview = redact_secrets(accumulated, secrets)
            if len(clean_preview) > 3900:
                clean_preview = clean_preview[:3900] + "\n..."
            if status_msg is None:
                try:
                    status_msg = await bot.send_message(
                        chat_id=chat_id,
                        text=clean_preview + " ▌",
                        reply_to_message_id=reply_target_id,
                        disable_web_page_preview=True,
                    )
                    last_edit_ts = now
                    last_edit_len = len(clean_preview)
                except Exception:
                    pass
                return

            try:
                await status_msg.edit_text(
                    clean_preview + " ▌",
                    disable_web_page_preview=True,
                )
                last_edit_ts = now
                last_edit_len = len(clean_preview)
            except TelegramRetryAfter as ra:
                last_edit_ts = now + float(ra.retry_after)
            except Exception:
                pass

        result = await deps.gemini.generate_with_fallback(
            candidate_models=plan.candidates,
            contents=contents,
            system_prompt=system_prompt,
            on_text_chunk=None if deps.serverless_mode else _on_chunk,
            prechecked_tokens=plan.checked_tokens,
            defer_usage_record=True,
            request_timeout_sec=12.0 if plan.tier == "light" else 25.0,
            thinking_override="minimal" if plan.tier == "light" else None,
        )

        await _stop_loading_anim()
        reply_text = result.text or "I couldn't generate a response for that. Could you rephrase?"

        # Send reply to Telegram IMMEDIATELY before persisting quota/memory/cache
        await send_formatted_response(
            bot=bot,
            chat_id=chat_id,
            deps=deps,
            raw_markdown=reply_text,
            status_message=status_msg,
            reply_to_message_id=reply_target_id,
        )

        turn_user_summary = (
            f"[{media.media_kind}: {media.file_name or 'attachment'}] {prompt_text}".strip()
            if media
            else prompt_text
        )
        post_tasks: list[Any] = [
            deps.quota.record_model_usage(result.model, result.total_tokens),
            deps.quota.record_user_usage(user_id),
            deps.memory.record_exchange(
                chat_id=chat_id,
                user_id=user_id,
                user_text=turn_user_summary,
                model_text=reply_text,
                known_turn_count=len(history_contents),
            ),
        ]
        if cache_eligible and not history_contents:
            post_tasks.append(
                deps.router.set_cached(
                    prompt=prompt_text,
                    mode=mode,
                    model=result.model,
                    response_text=reply_text,
                )
            )
        await asyncio.gather(*post_tasks)

    except AllModelsExhaustedError:
        await _stop_loading_anim()
        await _reply_or_edit_status(message, status_msg, deps.config.zero_cost.limit_reached_message)
    except Exception as exc:
        await _stop_loading_anim()
        logger.exception(
            "Error processing AI request in chat %s: %s",
            chat_id,
            redact_secrets(str(exc), deps.config.secrets.secret_values()),
        )
        await _reply_or_edit_status(
            message,
            status_msg,
            "Something went wrong while processing that request. Please try again in a moment.",
        )
    finally:
        await _stop_loading_anim()
        if media_payload is not None:
            await cleanup_media_payload(deps.gemini, media_payload)
