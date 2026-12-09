"""Tests for SmartRouter heuristic classification, capability filtering, fallback, and cache."""

from __future__ import annotations

from pathlib import Path

import pytest

from bot.config import load_config
from bot.db import Database
from bot.quota import QuotaGuard
from bot.router import SmartRouter, classify_request


def test_heuristic_classification() -> None:
    assert classify_request(text="hey how are you?")[0] == "light"
    assert classify_request(text="```python\nprint(1)\n```")[0] == "standard"
    assert classify_request(text="Please prove the integral of e^(-x^2) using polar coordinates")[0] == "reasoning"
    assert classify_request(text="Help with this", media_kind="photo")[0] == "standard"
    assert classify_request(text="Transcribe this", media_kind="voice")[0] == "multimodal_av"
    assert classify_request(text="/imagine a neon cyber cat")[0] == "image_gen"
    assert classify_request(text="draw me an illustration of a mountain")[0] == "image_gen"


@pytest.mark.asyncio
async def test_router_capability_filtering_quota_fallback_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestFakeKey1234567890abcdefghij")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "999")

    cfg = load_config("config.yaml", env_path=None)
    db = Database(tmp_path / "router.db")
    await db.connect()
    try:
        guard = QuotaGuard(db, cfg)
        router = SmartRouter(cfg, db, guard)

        # Vision request must exclude Gemma models (supports_vision: false)
        plan_img = await router.route(text="What is in this photo?", media_kind="photo")
        assert plan_img.tier == "standard"
        for m in plan_img.candidates:
            assert cfg.models[m].supports_vision

        # Reasoning request puts gemini-4-hydrogen first; put it on cooldown -> falls back
        plan_math = await router.route(text="Prove Euler's theorem")
        assert plan_math.candidates[0] == "gemini-4-hydrogen"
        guard.set_model_cooldown("gemini-4-hydrogen", seconds=60.0)
        plan_math_fb = await router.route(text="Prove Euler's theorem")
        assert "gemini-4-hydrogen" not in plan_math_fb.candidates
        assert plan_math_fb.candidates[0] == "gemini-3.8-flash"

        # Prompt cache hit
        await router.set_cached(
            prompt="What is Python?",
            mode="balanced",
            model="gemini-3.5-flash-lite",
            response_text="Python is a programming language.",
        )
        hit = await router.get_cached(prompt="  what   is python? ", mode="balanced")
        assert hit is not None
        assert hit[1] == "Python is a programming language."
    finally:
        await db.close()
