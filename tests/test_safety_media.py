"""Tests for secret redaction, owner escalation, ZIP safety, and /forgetme."""

from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path

import pytest

from bot.db import Database
from bot.media import UnsafeArchiveError, safe_extract_zip_text
from bot.safety import SecretRedactingFilter, needs_owner_attention, redact_secrets


def test_secret_redaction_and_logging_filter() -> None:
    fake_gemini = "AIzaSyFakeKeyValue1234567890ABCDEFGHIJK"
    fake_tg = "123456789:AAFakeBotToken_1234567890abcdefghijk"
    msg = f"Failed url=https://example.com?key={fake_gemini} token={fake_tg}"
    redacted = redact_secrets(msg, (fake_gemini, fake_tg))
    assert fake_gemini not in redacted
    assert fake_tg not in redacted
    assert "[REDACTED]" in redacted

    filt = SecretRedactingFilter((fake_gemini, fake_tg))
    rec = logging.LogRecord("test", logging.ERROR, "", 0, "Leak %s", (fake_tg,), None)
    filt.filter(rec)
    formatted = rec.getMessage()
    assert fake_tg not in formatted


def test_owner_escalation_triggers_and_ignores_coding() -> None:
    assert needs_owner_attention("Can I pay Souradipta via UPI for this project?").escalate
    assert needs_owner_attention("Please schedule a Zoom call with Souradipta tomorrow").escalate
    assert needs_owner_attention("What is Souradipta's phone number?").escalate

    # Technical questions should NOT trigger owner escalation
    assert not needs_owner_attention("How do I implement a Stripe payment webhook in Python?").escalate
    assert not needs_owner_attention("Write SQL schema for invoices table").escalate


def test_zip_safety_zip_slip_and_valid_extraction() -> None:
    # Zip-slip attempt
    bad_buf = io.BytesIO()
    with zipfile.ZipFile(bad_buf, "w") as zf:
        zf.writestr("../../etc/passwd", "root:x:0:0")
    with pytest.raises(UnsafeArchiveError):
        safe_extract_zip_text(bad_buf.getvalue())

    # Valid archive
    good_buf = io.BytesIO()
    with zipfile.ZipFile(good_buf, "w") as zf:
        zf.writestr("src/app.py", "print('hello')")
        zf.writestr("assets/logo.png", b"\x89PNG\x00\x01")
    extracted = safe_extract_zip_text(good_buf.getvalue())
    assert "src/app.py" in extracted
    assert "print('hello')" in extracted
    assert "assets/logo.png (binary/unsupported)" in extracted


@pytest.mark.asyncio
async def test_forgetme_deletes_user_and_private_turns(tmp_path: Path) -> None:
    db = Database(tmp_path / "forget.db")
    await db.connect()
    try:
        await db.upsert_user(user_id=555, username="alice", first_name="Alice")
        await db.upsert_chat(chat_id=555, chat_type="private", title="Alice")
        await db.add_turn(chat_id=555, role="user", content="My secret note", user_id=555)
        await db.add_turn(chat_id=-1001, role="user", content="Group msg", user_id=555)

        await db.forget_user(555)
        assert await db.get_user(555) is None
        assert await db.get_turns(555) == []
        group_turns = await db.get_turns(-1001)
        assert len(group_turns) == 1
        assert group_turns[0]["user_id"] is None
    finally:
        await db.close()
