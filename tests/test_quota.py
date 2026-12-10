"""Tests for QuotaGuard, strict free-tier validation, PT reset, and 429 fallback."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bot.config import ConfigError, load_config
from bot.db import Database
from bot.gemini_client import AllModelsExhaustedError, GeminiClient
from bot.quota import QuotaGuard


def _write_test_config(tmp_path: Path, extra_model: str = "") -> Path:
    cfg_text = """
bot:
  brand_name: "Test Bot"
  owner_display_name: "Souradipta"
  intro_message: "Hi"
  default_mode: "balanced"
zero_cost:
  strict_free_tier: true
  paid_only_blocklist: ["gemini-4-carbon", "gemini-nano-banana"]
  safety_threshold: 0.85
  reset_timezone: "America/Los_Angeles"
  max_429_retries: 2
  backoff_base_sec: 0.01
  backoff_max_sec: 0.02
  limit_reached_message: "I'm at my limit for now, please try again in a bit."
fair_use:
  messages_per_hour: 2
  messages_per_day: 3
  exempt_owner: true
features:
  image_generation:
    enabled: false
    disabled_message: "Disabled"
  llm_routing_fallback: false
  prompt_cache_ttl_sec: 600
  math_png_rendering: true
  max_math_images_per_reply: 4
memory:
  max_turns: 12
  summarize_after_turns: 16
  summary_max_tokens: 200
media:
  telegram_max_download_bytes: 20971520
  inline_max_bytes: 4194304
  max_zip_files: 25
  max_zip_uncompressed_bytes: 10485760
  max_extracted_text_chars: 40000
  pending_media_ttl_sec: 900
models:
  gemini-3.5-flash-lite:
    free_tier: true
    rpm: 5
    tpm: 1000
    rpd: 10
    max_output_tokens: 1024
  gemini-3.6-flash:
    free_tier: true
    rpm: 5
    tpm: 1000
    rpd: 10
    max_output_tokens: 1024
""" + extra_model + """
routing_tiers:
  light: ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
  standard: ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
"""
    path = tmp_path / "config.yaml"
    path.write_text(cfg_text, encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_quota_85_percent_rpm_tpm_rpd_and_pt_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config(_write_test_config(tmp_path), env_path=None)
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        guard = QuotaGuard(db, cfg)
        tz = ZoneInfo("America/Los_Angeles")
        t_before_midnight = datetime(2026, 12, 8, 23, 50, 0, tzinfo=tz).timestamp()

        # RPM=5 * 0.85 = 4.25 -> cap=4
        for i in range(4):
            d = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=50, now=t_before_midnight + i)
            assert d.allowed
            await guard.record_model_usage("gemini-3.5-flash-lite", 50, now=t_before_midnight + i)

        # 5th request in the same minute must be blocked at 85% RPM threshold
        d_blocked = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=50, now=t_before_midnight + 10)
        assert not d_blocked.allowed
        assert "RPM" in d_blocked.reason

        # Wait > 60s -> RPM clears, check TPM cap (1000 * 0.85 = 850) within same minute
        t_later = t_before_midnight + 70
        await guard.record_model_usage("gemini-3.5-flash-lite", 300, now=t_later)
        await guard.record_model_usage("gemini-3.5-flash-lite", 300, now=t_later + 1)
        d_tpm_block = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=300, now=t_later + 2)
        assert not d_tpm_block.allowed  # 600 + 300 = 900 > 850 (even though RPM is only 2/4)
        assert "TPM" in d_tpm_block.reason

        # RPD cap = floor(10 * 0.85) = 8; we used 4 + 2 = 6 so far; record 2 more spaced >60s apart (still before midnight PT)
        t_still_same_day = t_later + 120
        for i in range(2):
            await guard.record_model_usage("gemini-3.5-flash-lite", 10, now=t_still_same_day + i * 70)

        d_rpd_block = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=10, now=t_still_same_day + 200)
        assert not d_rpd_block.allowed
        assert "RPD" in d_rpd_block.reason

        # After midnight PT -> RPD resets!
        t_next_pt_day = datetime(2026, 12, 9, 0, 1, 0, tzinfo=tz).timestamp()
        d_reset = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=10, now=t_next_pt_day)
        assert d_reset.allowed
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fair_use_and_owner_exemption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config(_write_test_config(tmp_path), env_path=None)
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        guard = QuotaGuard(db, cfg)
        now = 1_700_000_000.0

        # Regular user capped at 2/hour
        for i in range(2):
            fu = await guard.check_user_fair_use(1001, now=now + i)
            assert fu.allowed
            await guard.record_user_usage(1001, now=now + i)

        fu_blocked = await guard.check_user_fair_use(1001, now=now + 10)
        assert not fu_blocked.allowed

        # Owner (999) is always exempt
        for i in range(5):
            fu_owner = await guard.check_user_fair_use(999, now=now + i)
            assert fu_owner.allowed
            assert fu_owner.reason == "owner_exempt"
    finally:
        await db.close()


def test_strict_free_tier_rejects_paid_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    paid_extra = """
  gemini-4-carbon:
    free_tier: true
    rpm: 5
    tpm: 1000
    rpd: 10
    max_output_tokens: 1024
"""
    with pytest.raises(ConfigError):
        load_config(_write_test_config(tmp_path, extra_model=paid_extra), env_path=None)


@pytest.mark.asyncio
async def test_429_retries_at_most_twice_then_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config(_write_test_config(tmp_path), env_path=None)
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        guard = QuotaGuard(db, cfg)
        client = GeminiClient(cfg, guard)

        calls: list[str] = []

        async def fake_invoke(*, model_name, contents, gen_cfg, on_text_chunk):
            calls.append(model_name)
            if model_name == "gemini-3.5-flash-lite":
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return "Fallback answer!", 42

        async def fake_count(*_args, **_kwargs):
            return 20

        monkeypatch.setattr(client, "_invoke_model", fake_invoke)
        monkeypatch.setattr(client, "estimate_tokens", fake_count)

        res = await client.generate_with_fallback(
            candidate_models=("gemini-3.5-flash-lite", "gemini-3.6-flash"),
            contents=["hello"],
        )
        # 1 initial + 2 retries on primary = 3 calls, then 1 call on fallback
        assert calls == [
            "gemini-3.5-flash-lite",
            "gemini-3.5-flash-lite",
            "gemini-3.5-flash-lite",
            "gemini-3.6-flash",
        ]
        assert res.model == "gemini-3.6-flash"
        assert res.text == "Fallback answer!"

        # If both fail with 429 -> AllModelsExhaustedError
        async def always_429(*, model_name, contents, gen_cfg, on_text_chunk):
            raise RuntimeError("429 RESOURCE_EXHAUSTED")

        monkeypatch.setattr(client, "_invoke_model", always_429)
        with pytest.raises(AllModelsExhaustedError):
            await client.generate_with_fallback(
                candidate_models=("gemini-3.6-flash",),
                contents=["hello"],
            )
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_503_falls_back_immediately_with_cooldown_and_deferred_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config(_write_test_config(tmp_path), env_path=None)
    db = Database(tmp_path / "test503.db")
    await db.connect()
    try:
        guard = QuotaGuard(db, cfg)
        client = GeminiClient(cfg, guard)
        calls: list[str] = []

        async def fake_invoke(*, model_name, contents, gen_cfg, on_text_chunk):
            calls.append(model_name)
            if model_name == "gemini-3.5-flash-lite":
                raise RuntimeError("503 UNAVAILABLE")
            return "Fast fallback!", 30

        async def fake_count(*_args, **_kwargs):
            return 20

        monkeypatch.setattr(client, "_invoke_model", fake_invoke)
        monkeypatch.setattr(client, "estimate_tokens", fake_count)

        res = await client.generate_with_fallback(
            candidate_models=("gemini-3.5-flash-lite", "gemini-3.6-flash"),
            contents=["hi"],
            prechecked_tokens=500,
            defer_usage_record=True,
        )
        # 503 must NOT retry primary when fallback exists
        assert calls == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]
        assert res.model == "gemini-3.6-flash"
        assert res.text == "Fast fallback!"

        # Overloaded model should be on temporary cooldown
        d_primary = await guard.check_model_available("gemini-3.5-flash-lite", estimated_tokens=20)
        assert not d_primary.allowed

        # Usage was deferred, so daily usage is still empty until caller records it
        snap = await db.get_models_usage_snapshot(0.0, guard.current_pt_date())
        assert snap == {}
    finally:
        await db.close()
