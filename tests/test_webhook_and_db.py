"""Tests for webhook secret verification, update deduplication, and Postgres SQL translation."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as webhook_main
from bot.config import load_config
from bot.db import Database


def test_postgres_placeholder_conversion() -> None:
    sql = "SELECT * FROM users WHERE user_id = ? AND mode = ?"
    assert Database._to_pg(sql) == "SELECT * FROM users WHERE user_id = $1 AND mode = $2"

    dsn, ssl_arg = Database._prepare_pg_dsn_and_ssl(
        "postgresql://postgres.abc:secret@aws-0-ap-south-1.pooler.supabase.com:6543/postgres?pgbouncer=true"
    )
    assert "pgbouncer" not in dsn
    assert ssl_arg == "require"


@pytest.mark.asyncio
async def test_update_id_deduplication_and_ping(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "dedup.db")
    await db.connect()
    try:
        assert await db.ping() is True
        assert await db.try_claim_update_id(10001) is True
        # Duplicate Telegram webhook retry must be rejected
        assert await db.try_claim_update_id(10001) is False
        assert await db.try_claim_update_id(10002) is True
    finally:
        await db.close()


def test_webhook_rejects_invalid_secret_and_health_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "web.db"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("WEBHOOK_SECRET", "super-secret-token")
    monkeypatch.setenv("BOT_USERNAME", "TestCompanionBot")

    # Reset singleton so test uses tmp_path DB
    webhook_main._RUNTIME = None

    with TestClient(webhook_main.app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json() == {"status": "ok", "db": "sqlite"}

        # Missing or wrong secret -> 403
        r_bad = client.post("/api/webhook", json={"update_id": 1})
        assert r_bad.status_code == 403

        r_wrong = client.post(
            "/api/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert r_wrong.status_code == 403

        # Valid secret + duplicate update_id handling
        sample_update = {
            "update_id": 50001,
            "message": {
                "message_id": 1,
                "date": 1700000000,
                "chat": {"id": 999, "type": "private"},
                "from": {"id": 999, "is_bot": False, "first_name": "Owner"},
                "text": "",
            },
        }
        r_ok = client.post(
            "/api/webhook",
            json=sample_update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "super-secret-token"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True}

        r_dup = client.post(
            "/api/webhook",
            json=sample_update,
            headers={"X-Telegram-Bot-Api-Secret-Token": "super-secret-token"},
        )
        assert r_dup.status_code == 200
        assert r_dup.json() == {"ok": True, "duplicate": True}

    webhook_main._RUNTIME = None
