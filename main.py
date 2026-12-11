"""Vercel FastAPI ASGI webhook & health entrypoint for CodeCrafters_org's Side Companion."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
from dataclasses import dataclass

if os.getenv("VERCEL") or not os.access(os.path.expanduser("~"), os.W_OK):
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request

from bot.config import AppConfig, load_config
from bot.db import Database
from bot.gemini_client import GeminiClient
from bot.handlers import build_root_router
from bot.handlers.common import BotDeps
from bot.main import configure_logging, register_bot_commands
from bot.memory import MemoryManager
from bot.quota import QuotaGuard
from bot.router import SmartRouter
from bot.safety import redact_secrets

logger = logging.getLogger(__name__)
app = FastAPI(title="CodeCrafters_org Side Companion", docs_url=None, redoc_url=None)


@dataclass
class _Runtime:
    loop: asyncio.AbstractEventLoop
    config: AppConfig
    db: Database
    bot: Bot
    dp: Dispatcher
    deps: BotDeps
    webhook_synced: bool = False
    commands_synced: bool = False


_RUNTIME: _Runtime | None = None
_INIT_LOCK: asyncio.Lock | None = None
_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


async def _get_runtime() -> _Runtime:
    global _RUNTIME, _INIT_LOCK, _LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _RUNTIME is not None and _RUNTIME.loop is loop:
        return _RUNTIME

    if _INIT_LOCK is None or _LOCK_LOOP is not loop:
        _INIT_LOCK = asyncio.Lock()
        _LOCK_LOOP = loop

    async with _INIT_LOCK:
        if _RUNTIME is not None and _RUNTIME.loop is loop:
            return _RUNTIME

        # Clean up stale runtime if event loop changed
        if _RUNTIME is not None:
            try:
                await _RUNTIME.bot.session.close()
                await _RUNTIME.db.close()
            except Exception:
                pass
            _RUNTIME = None

        config = load_config("config.yaml", env_path=".env", require_secrets=True)
        configure_logging(config)

        db = Database(
            db_path=config.secrets.database_path,
            database_url=config.secrets.database_url,
        )
        await db.connect()

        quota = QuotaGuard(db, config)
        router = SmartRouter(config, db, quota)
        gemini = GeminiClient(config, quota)
        memory = MemoryManager(config, db, router, gemini)

        bot = Bot(
            token=config.secrets.telegram_bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        deps = BotDeps(
            config=config,
            db=db,
            quota=quota,
            router=router,
            gemini=gemini,
            memory=memory,
            bot_username=config.secrets.bot_username,
            bot_id=bot.id,
            serverless_mode=True,
        )

        dp = Dispatcher()
        dp["deps"] = deps
        dp.include_router(build_root_router())

        _RUNTIME = _Runtime(
            loop=loop,
            config=config,
            db=db,
            bot=bot,
            dp=dp,
            deps=deps,
        )
        return _RUNTIME


def _effective_webhook_secret(config: AppConfig) -> str:
    """Return explicit WEBHOOK_SECRET, or a deterministic token-derived secret on Vercel."""
    explicit = config.secrets.webhook_secret.strip()
    if explicit:
        return explicit
    if os.getenv("VERCEL"):
        return hmac.new(
            config.secrets.telegram_bot_token.encode("utf-8"),
            b"codecrafters-telegram-webhook-secret",
            hashlib.sha256,
        ).hexdigest()
    return ""


def _resolve_webhook_base_url(request: Request) -> str:
    """Resolve the public HTTPS base URL for this Vercel deployment."""
    explicit = os.getenv("WEBHOOK_BASE_URL", "").strip().rstrip("/")
    if explicit.startswith("https://"):
        return explicit

    prod_host = (
        os.getenv("VERCEL_PROJECT_PRODUCTION_URL", "")
        .strip()
        .removeprefix("https://")
        .removeprefix("http://")
        .strip("/")
    )
    if prod_host:
        return f"https://{prod_host}"

    raw_host = (
        request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    ).split(",")[0].strip()
    if raw_host and not raw_host.startswith(("localhost", "127.0.0.1", "testclient")):
        proto = (request.headers.get("x-forwarded-proto") or "").lower()
        if os.getenv("VERCEL") or proto == "https":
            return f"https://{raw_host}"
    return ""


async def _ensure_webhook_registered(rt: _Runtime, request: Request) -> tuple[str, str]:
    """Ensure Telegram points to this Vercel deployment's /api/webhook once per runtime."""
    base_url = _resolve_webhook_base_url(request)
    if not base_url:
        return "missing_base_url", ""

    target_url = f"{base_url}/api/webhook"
    if rt.webhook_synced:
        return "ok", target_url

    try:
        secret = _effective_webhook_secret(rt.config)
        await rt.bot.set_webhook(
            url=target_url,
            secret_token=secret or None,
            allowed_updates=["message", "channel_post", "callback_query"],
            drop_pending_updates=False,
        )
        await register_bot_commands(rt.bot)
        rt.webhook_synced = True
        rt.commands_synced = True
        return "configured", target_url
    except Exception as exc:
        safe_msg = redact_secrets(str(exc), rt.config.secrets.secret_values())
        logger.warning("Webhook auto-registration check failed: %s", safe_msg)
        return f"error: {type(exc).__name__}", target_url


@app.get("/")
@app.get("/api/health")
async def health_check(request: Request) -> dict[str, str]:
    """Liveness, Telegram webhook verification, & Supabase keep-alive endpoint."""
    try:
        rt = await _get_runtime()
        ok = await rt.db.ping()
        if ok:
            await rt.db.prune_processed_updates()
        resp: dict[str, str] = {
            "status": "ok" if ok else "degraded",
            "db": "postgres" if rt.db.is_postgres else "sqlite",
        }
        if os.getenv("VERCEL"):
            wh_status, wh_url = await _ensure_webhook_registered(rt, request)
            if wh_status:
                resp["webhook"] = wh_status
            if wh_url:
                resp["webhook_url"] = wh_url
        return resp
    except Exception as exc:
        raw_secrets = [
            v
            for v in (
                os.getenv("TELEGRAM_BOT_TOKEN", ""),
                os.getenv("GEMINI_API_KEY", ""),
                os.getenv("DATABASE_URL", ""),
                os.getenv("WEBHOOK_SECRET", ""),
            )
            if v
        ]
        safe_msg = redact_secrets(str(exc), raw_secrets)
        print(f"[health_check] {type(exc).__name__}: {safe_msg}", flush=True)
        logger.error("Health check failed (%s): %s", type(exc).__name__, safe_msg)
        raise HTTPException(
            status_code=500,
            detail=f"Health check failed ({type(exc).__name__}: {safe_msg[:220]})",
        ) from exc


@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, object]:
    """Receive Telegram webhook updates, verify secret token, deduplicate, and dispatch."""
    rt = await _get_runtime()
    expected_secret = _effective_webhook_secret(rt.config)
    if expected_secret:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, expected_secret
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")

    payload = await request.json()
    update = Update.model_validate(payload, context={"bot": rt.bot})

    # Prevent duplicate replies when Telegram retries a slow webhook
    claimed = await rt.db.try_claim_update_id(update.update_id)
    if not claimed:
        return {"ok": True, "duplicate": True}

    try:
        await rt.dp.feed_update(rt.bot, update)
    except Exception as exc:
        logger.exception(
            "Webhook update %s failed: %s",
            update.update_id,
            redact_secrets(str(exc), rt.config.secrets.secret_values()),
        )
    if os.getenv("VERCEL") and not rt.commands_synced:
        rt.commands_synced = True
        await register_bot_commands(rt.bot)
    return {"ok": True}
