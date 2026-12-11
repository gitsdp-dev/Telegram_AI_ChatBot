"""Tests for animated loading indicator, shortcut commands, and bot menu registration."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.config import load_config
from bot.db import Database
from bot.gemini_client import GenerationResult
from bot.handlers.commands import _SHORTCUT_SPECS, _handle_shortcut_command
from bot.handlers.common import BotDeps, process_ai_request
from bot.main import register_bot_commands
from bot.memory import MemoryManager
from bot.quota import QuotaGuard
from bot.router import SmartRouter


@pytest.mark.asyncio
async def test_animated_loading_bubble_runs_and_updates_to_final_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config("config.yaml", env_path=None)
    db = Database(tmp_path / "ux.db")
    await db.connect()
    try:
        quota = QuotaGuard(db, cfg)
        router = SmartRouter(cfg, db, quota)
        gemini = MagicMock()
        memory = MemoryManager(cfg, db, router, gemini)
        deps = BotDeps(
            config=cfg,
            db=db,
            quota=quota,
            router=router,
            gemini=gemini,
            memory=memory,
            serverless_mode=True,
        )

        edits: list[str] = []
        sent_texts: list[str] = []

        loading_msg = MagicMock()

        async def fake_edit_text(text: str, **_kwargs: object) -> MagicMock:
            edits.append(text)
            return loading_msg

        loading_msg.edit_text = AsyncMock(side_effect=fake_edit_text)

        bot = MagicMock()
        bot.send_chat_action = AsyncMock()

        async def fake_send_message(**kwargs: object) -> MagicMock:
            sent_texts.append(str(kwargs.get("text", "")))
            return loading_msg

        bot.send_message = AsyncMock(side_effect=fake_send_message)

        async def slow_generate(**_kwargs: object) -> GenerationResult:
            # Wait long enough (>0.85s) so at least 1 animation frame tick occurs
            await asyncio.sleep(1.05)
            return GenerationResult(text="Hey brother! Ready to help.", model="gemini-3.5-flash-lite", total_tokens=42)

        gemini.generate_with_fallback = AsyncMock(side_effect=slow_generate)

        msg = MagicMock()
        msg.from_user = SimpleNamespace(id=999, is_bot=False, username="owner", first_name="Owner")
        msg.chat = SimpleNamespace(id=999, type="private", full_name="Owner")
        msg.message_id = 10
        msg.reply = AsyncMock()

        await process_ai_request(
            bot=bot,
            deps=deps,
            message=msg,
            user_id=999,
            chat_id=999,
            chat_type="private",
            prompt_text="hi brother",
        )

        # Initial loading bubble sent immediately, animated at least once, then edited to final answer
        assert sent_texts and "Thinking" in sent_texts[0]
        assert any("○●○" in e for e in edits)
        assert edits[-1] == "Hey brother! Ready to help."
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_shortcut_commands_and_menu_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config("config.yaml", env_path=None)
    db = Database(tmp_path / "cmd.db")
    await db.connect()
    try:
        quota = QuotaGuard(db, cfg)
        router = SmartRouter(cfg, db, quota)
        gemini = MagicMock()
        memory = MemoryManager(cfg, db, router, gemini)
        deps = BotDeps(config=cfg, db=db, quota=quota, router=router, gemini=gemini, memory=memory)

        # Menu registration includes new helpful commands
        bot = MagicMock()
        bot.set_my_commands = AsyncMock()
        await register_bot_commands(bot)
        cmds = [c.command for c in bot.set_my_commands.call_args.args[0]]
        for expected in ("start", "ask", "summarize", "explain", "translate", "rewrite", "code", "mode", "help"):
            assert expected in cmds

        # Empty /ask shows friendly usage hint instead of failing
        msg_empty = MagicMock()
        msg_empty.from_user = SimpleNamespace(id=999, is_bot=False, username="owner", first_name="Owner")
        msg_empty.chat = SimpleNamespace(id=999, type="private", full_name="Owner")
        msg_empty.photo = msg_empty.voice = msg_empty.audio = msg_empty.video = msg_empty.video_note = msg_empty.animation = msg_empty.document = None
        msg_empty.reply_to_message = None
        msg_empty.reply = AsyncMock()
        await _handle_shortcut_command(
            msg_empty, SimpleNamespace(args=""), bot, deps, _SHORTCUT_SPECS["ask"]
        )
        msg_empty.reply.assert_awaited_once()
        assert "/ask" in msg_empty.reply.call_args.args[0]

        # Replying to a message with /summarize passes replied text + instruction
        captured: dict[str, object] = {}

        async def fake_process(**kwargs: object) -> None:
            captured.update(kwargs)

        monkeypatch.setattr("bot.handlers.commands.process_ai_request", fake_process)
        msg_reply = MagicMock()
        msg_reply.from_user = SimpleNamespace(id=999, is_bot=False, username="owner", first_name="Owner")
        msg_reply.chat = SimpleNamespace(id=999, type="private", full_name="Owner")
        msg_reply.photo = msg_reply.voice = msg_reply.audio = msg_reply.video = msg_reply.video_note = msg_reply.animation = msg_reply.document = None
        msg_reply.reply_to_message = SimpleNamespace(
            text="Long article content here...",
            caption=None,
            photo=None, voice=None, audio=None, video=None, video_note=None, animation=None, document=None,
        )
        await _handle_shortcut_command(
            msg_reply, SimpleNamespace(args=""), bot, deps, _SHORTCUT_SPECS["summarize"]
        )
        assert "Summarize" in str(captured["prompt_text"])
        assert "Long article content here..." in str(captured["extra_context"])
    finally:
        await db.close()


def test_vercel_webhook_syncs_commands_once_after_deploy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    import main as webhook_main
    from aiogram import Bot

    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "cmd_sync.db"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("WEBHOOK_SECRET", "secret123")
    monkeypatch.setenv("BOT_USERNAME", "TestBot")

    orig_getenv = os.getenv
    monkeypatch.setattr(
        "bot.db.os",
        SimpleNamespace(getenv=lambda k, default=None: "" if k == "VERCEL" else orig_getenv(k, default)),
    )

    sync_calls = 0

    async def fake_set_commands(self: Bot, *_args: object, **_kwargs: object) -> bool:
        nonlocal sync_calls
        sync_calls += 1
        return True

    async def fake_bot_call(self: Bot, method: object, **_kwargs: object) -> MagicMock:
        return MagicMock()

    monkeypatch.setattr(Bot, "set_my_commands", fake_set_commands)
    monkeypatch.setattr(Bot, "__call__", fake_bot_call)

    webhook_main._RUNTIME = None
    with TestClient(webhook_main.app) as client:
        r = client.post(
            "/api/webhook",
            json={
                "update_id": 88001,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 999, "type": "private"},
                    "from": {"id": 999, "is_bot": False, "first_name": "Owner"},
                    "text": "",
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": "secret123"},
        )
        assert r.status_code == 200
        assert sync_calls == 1
    webhook_main._RUNTIME = None
