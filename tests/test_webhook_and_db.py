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


def test_postgres_dsn_bracketed_host_and_special_password() -> None:
    # Unwrap accidental brackets around hostname (the exact Vercel/Supabase ValueError cause)
    dsn, ssl_arg = Database._prepare_pg_dsn_and_ssl(
        '"postgresql://postgres.ref:my@pass[1]#x@[aws-1-ap-south-1.pooler.supabase.com]:6543/postgres?pgbouncer=true&connection_limit=1"'
    )
    assert dsn == (
        "postgresql://postgres.ref:my%40pass%5B1%5D%23x@aws-1-ap-south-1.pooler.supabase.com:6543/postgres"
    )
    assert ssl_arg == "require"

    # Preserve valid IPv6 literal brackets and already percent-encoded password chars
    ipv6_dsn, ipv6_ssl = Database._prepare_pg_dsn_and_ssl(
        "postgres://user:p%40ss@[2001:db8::1]:5432/app?sslmode=disable"
    )
    assert ipv6_dsn == "postgres://user:p%40ss@[2001:db8::1]:5432/app"
    assert ipv6_ssl == "disable"

    # Quoted DATABASE_URL is recognized as Postgres
    db_quoted = Database(database_url="'postgresql://u:p@aws-1-ap-south-1.pooler.supabase.com:6543/postgres'")
    assert db_quoted.is_postgres is True

    # Bracketed password fallback strips outer [ ]
    dsn_b, _ = Database._prepare_pg_dsn_and_ssl(
        "postgresql://postgres.ref:[MyRealPass]@aws-1-ap-south-1.pooler.supabase.com:6543/postgres"
    )
    unwrapped = Database._strip_bracketed_password_in_dsn(dsn_b)
    assert unwrapped == "postgresql://postgres.ref:MyRealPass@aws-1-ap-south-1.pooler.supabase.com:6543/postgres"


@pytest.mark.asyncio
async def test_postgres_placeholder_password_rejected() -> None:
    db = Database(
        database_url="postgresql://postgres.ref:[YOUR-PASSWORD]@aws-1-ap-south-1.pooler.supabase.com:6543/postgres"
    )
    with pytest.raises(RuntimeError, match="YOUR-PASSWORD"):
        await db.connect()


def test_vercel_health_auto_registers_webhook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "official-tbot-1st.vercel.app")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "vercel_test.db"))
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("WEBHOOK_SECRET", "")
    monkeypatch.setenv("BOT_USERNAME", "gitlegendsdp_bot")

    # Allow SQLite fallback in unit test without touching real Postgres
    import os
    from types import SimpleNamespace

    orig_getenv = os.getenv
    monkeypatch.setattr(
        "bot.db.os",
        SimpleNamespace(getenv=lambda k, default=None: "" if k == "VERCEL" else orig_getenv(k, default)),
    )

    from aiogram import Bot

    recorded: dict[str, object] = {}

    async def fake_set_webhook(self: Bot, *, url: str, secret_token: str | None = None, **kwargs: object) -> bool:
        recorded["url"] = url
        recorded["secret_token"] = secret_token
        recorded["allowed_updates"] = kwargs.get("allowed_updates")
        return True

    async def fake_set_my_commands(self: Bot, *_args: object, **_kwargs: object) -> bool:
        recorded["commands_synced"] = True
        return True

    monkeypatch.setattr(Bot, "set_webhook", fake_set_webhook)
    monkeypatch.setattr(Bot, "set_my_commands", fake_set_my_commands)

    webhook_main._RUNTIME = None
    with TestClient(webhook_main.app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        body = r_health.json()
        assert body["status"] == "ok"
        assert body["webhook"] == "configured"
        assert body["webhook_url"] == "https://official-tbot-1st.vercel.app/api/webhook"
        assert recorded["url"] == "https://official-tbot-1st.vercel.app/api/webhook"
        assert isinstance(recorded["secret_token"], str) and len(recorded["secret_token"]) == 64
        assert recorded["commands_synced"] is True

        # Derived deterministic secret protects /api/webhook on Vercel even when WEBHOOK_SECRET is unset
        r_forbidden = client.post("/api/webhook", json={"update_id": 1})
        assert r_forbidden.status_code == 403

        r_ok = client.post(
            "/api/webhook",
            json={
                "update_id": 77701,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 999, "type": "private"},
                    "from": {"id": 999, "is_bot": False, "first_name": "Owner"},
                    "text": "",
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": str(recorded["secret_token"])},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"ok": True}

    webhook_main._RUNTIME = None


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

        # Batch turns & batched model usage snapshot
        await db.add_turns_batch(
            12345,
            [("user", "hi brother", 12345), ("model", "Hey there!", None)],
        )
        recent = await db.get_recent_turns(12345, 10)
        assert [t["role"] for t in recent] == ["user", "model"]
        assert [t["content"] for t in recent] == ["hi brother", "Hey there!"]

        import time
        now = time.time()
        await db.record_model_usage_rows("gemini-3.5-flash-lite", now, "2026-12-10", 120)
        await db.record_model_usage_rows("gemini-3.6-flash", now, "2026-12-10", 250)
        snap = await db.get_models_usage_snapshot(now - 60.0, "2026-12-10")
        assert snap["gemini-3.5-flash-lite"] == (1, 120, 1)
        assert snap["gemini-3.6-flash"] == (1, 250, 1)

        await db.prune_processed_updates(older_than_sec=-1.0)
        assert await db.try_claim_update_id(10001) is True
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
