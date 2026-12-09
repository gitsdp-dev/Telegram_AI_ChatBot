"""Typed configuration loader combining .env secrets and config.yaml settings."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv


class ConfigError(ValueError):
    """Raised when configuration or required secrets are invalid or unsafe."""


@dataclass(frozen=True)
class SecretsConfig:
    """Sensitive credentials loaded strictly from environment variables."""

    telegram_bot_token: str = field(repr=False)
    gemini_api_key: str = field(repr=False)
    owner_telegram_id: int
    database_path: str = "data/bot.db"
    database_url: str = field(default="", repr=False)
    webhook_secret: str = field(default="", repr=False)
    bot_username: str = ""
    log_level: str = "INFO"

    def __repr__(self) -> str:
        return (
            "SecretsConfig(telegram_bot_token='***', gemini_api_key='***', "
            f"owner_telegram_id={self.owner_telegram_id}, "
            f"database_path={self.database_path!r}, "
            f"database_url={'***' if self.database_url else ''!r}, "
            f"log_level={self.log_level!r})"
        )

    def secret_values(self) -> tuple[str, ...]:
        """Return non-empty secret strings that must never appear in logs or replies."""
        return tuple(
            v
            for v in (
                self.telegram_bot_token,
                self.gemini_api_key,
                self.database_url,
                self.webhook_secret,
            )
            if v
        )


@dataclass(frozen=True)
class BotConfig:
    brand_name: str
    owner_display_name: str
    intro_message: str
    default_mode: str
    stream_edit_interval_sec: float
    stream_min_delta_chars: int
    max_telegram_message_chars: int
    code_file_threshold_chars: int
    handle_channel_posts: bool
    handle_channel_comments: bool


@dataclass(frozen=True)
class ZeroCostConfig:
    strict_free_tier: bool
    paid_only_blocklist: tuple[str, ...]
    safety_threshold: float
    reset_timezone: str
    max_429_retries: int
    backoff_base_sec: float
    backoff_max_sec: float
    limit_reached_message: str


@dataclass(frozen=True)
class FairUseConfig:
    messages_per_hour: int
    messages_per_day: int
    exempt_owner: bool


@dataclass(frozen=True)
class ImageGenFeatureConfig:
    enabled: bool
    disabled_message: str


@dataclass(frozen=True)
class FeaturesConfig:
    image_generation: ImageGenFeatureConfig
    llm_routing_fallback: bool
    prompt_cache_ttl_sec: int
    math_png_rendering: bool
    max_math_images_per_reply: int


@dataclass(frozen=True)
class MemoryConfig:
    max_turns: int
    summarize_after_turns: int
    summary_max_tokens: int


@dataclass(frozen=True)
class MediaConfig:
    telegram_max_download_bytes: int
    inline_max_bytes: int
    max_zip_files: int
    max_zip_uncompressed_bytes: int
    max_extracted_text_chars: int
    pending_media_ttl_sec: int


@dataclass(frozen=True)
class ModelSpec:
    name: str
    free_tier: bool
    rpm: int
    tpm: int
    rpd: int
    max_output_tokens: int
    supports_vision: bool = True
    supports_audio_video: bool = True
    supports_system_instruction: bool = True
    supports_thinking: bool = False
    thinking_level: str | None = None


@dataclass(frozen=True)
class AppConfig:
    secrets: SecretsConfig
    bot: BotConfig
    zero_cost: ZeroCostConfig
    fair_use: FairUseConfig
    features: FeaturesConfig
    memory: MemoryConfig
    media: MediaConfig
    models: dict[str, ModelSpec]
    routing_tiers: dict[str, tuple[str, ...]]


def _is_paid_blocklisted(model_name: str, blocklist: tuple[str, ...]) -> bool:
    lowered = model_name.lower()
    return any(blocked.lower() in lowered for blocked in blocklist)


def _require_section(raw: dict[str, Any], key: str) -> dict[str, Any]:
    val = raw.get(key)
    if not isinstance(val, dict):
        raise ConfigError(f"Missing or invalid '{key}' section in config.yaml")
    return val


def load_config(
    config_path: str | Path = "config.yaml",
    env_path: str | Path | None = ".env",
    *,
    require_secrets: bool = True,
) -> AppConfig:
    """Load configuration from config.yaml and environment variables."""
    if env_path is not None and Path(env_path).exists():
        load_dotenv(dotenv_path=env_path, override=False)

    cfg_file = Path(config_path)
    if not cfg_file.exists():
        raise ConfigError(f"Configuration file not found: {cfg_file}")

    with cfg_file.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ConfigError("config.yaml must contain a YAML mapping at top level")

    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    owner_raw = os.getenv("OWNER_TELEGRAM_ID", "").strip()

    if require_secrets:
        if not telegram_token or telegram_token == "your_botfather_token_here":
            raise ConfigError("TELEGRAM_BOT_TOKEN must be set in .env or environment")
        if not gemini_key or gemini_key == "your_free_tier_gemini_api_key_here":
            raise ConfigError("GEMINI_API_KEY must be set in .env or environment")
        if not owner_raw:
            raise ConfigError("OWNER_TELEGRAM_ID must be set in .env or environment")

    try:
        owner_id = int(owner_raw) if owner_raw else 0
    except ValueError as exc:
        raise ConfigError("OWNER_TELEGRAM_ID must be a numeric Telegram user ID") from exc

    secrets = SecretsConfig(
        telegram_bot_token=telegram_token,
        gemini_api_key=gemini_key,
        owner_telegram_id=owner_id,
        database_path=os.getenv("DATABASE_PATH", "data/bot.db").strip() or "data/bot.db",
        database_url=os.getenv("DATABASE_URL", "").strip(),
        webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
        bot_username=os.getenv("BOT_USERNAME", "").strip().lstrip("@"),
        log_level=(os.getenv("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
    )

    bot_raw = _require_section(raw, "bot")
    bot_cfg = BotConfig(
        brand_name=str(bot_raw.get("brand_name", "CodeCrafters_org's Side Companion")),
        owner_display_name=str(bot_raw.get("owner_display_name", "Souradipta")),
        intro_message=str(
            bot_raw.get(
                "intro_message",
                "Hi, I am CodeCrafters_org's Side Companion and an AI Chat Companion "
                "which can solve any of your problems. Just ask me your question here.",
            )
        ),
        default_mode=str(bot_raw.get("default_mode", "balanced")),
        stream_edit_interval_sec=float(bot_raw.get("stream_edit_interval_sec", 1.5)),
        stream_min_delta_chars=int(bot_raw.get("stream_min_delta_chars", 140)),
        max_telegram_message_chars=int(bot_raw.get("max_telegram_message_chars", 4096)),
        code_file_threshold_chars=int(bot_raw.get("code_file_threshold_chars", 3500)),
        handle_channel_posts=bool(bot_raw.get("handle_channel_posts", True)),
        handle_channel_comments=bool(bot_raw.get("handle_channel_comments", True)),
    )

    zc_raw = _require_section(raw, "zero_cost")
    blocklist = tuple(str(x) for x in zc_raw.get("paid_only_blocklist", []))
    threshold = float(zc_raw.get("safety_threshold", 0.85))
    if not (0.1 <= threshold <= 1.0):
        raise ConfigError("zero_cost.safety_threshold must be between 0.1 and 1.0")
    max_retries = int(zc_raw.get("max_429_retries", 2))
    if max_retries > 2:
        raise ConfigError("zero_cost.max_429_retries must not exceed 2 (hard zero-cost rule)")

    zero_cost_cfg = ZeroCostConfig(
        strict_free_tier=bool(zc_raw.get("strict_free_tier", True)),
        paid_only_blocklist=blocklist,
        safety_threshold=threshold,
        reset_timezone=str(zc_raw.get("reset_timezone", "America/Los_Angeles")),
        max_429_retries=max_retries,
        backoff_base_sec=float(zc_raw.get("backoff_base_sec", 1.5)),
        backoff_max_sec=float(zc_raw.get("backoff_max_sec", 8.0)),
        limit_reached_message=str(
            zc_raw.get("limit_reached_message", "I'm at my limit for now, please try again in a bit.")
        ),
    )

    fu_raw = _require_section(raw, "fair_use")
    fair_use_cfg = FairUseConfig(
        messages_per_hour=int(fu_raw.get("messages_per_hour", 20)),
        messages_per_day=int(fu_raw.get("messages_per_day", 80)),
        exempt_owner=bool(fu_raw.get("exempt_owner", True)),
    )

    feat_raw = _require_section(raw, "features")
    img_raw = feat_raw.get("image_generation", {})
    if not isinstance(img_raw, dict):
        raise ConfigError("features.image_generation must be a mapping")
    features_cfg = FeaturesConfig(
        image_generation=ImageGenFeatureConfig(
            enabled=bool(img_raw.get("enabled", False)),
            disabled_message=str(
                img_raw.get(
                    "disabled_message",
                    "Image generation is disabled on the free tier.",
                )
            ),
        ),
        llm_routing_fallback=bool(feat_raw.get("llm_routing_fallback", False)),
        prompt_cache_ttl_sec=int(feat_raw.get("prompt_cache_ttl_sec", 600)),
        math_png_rendering=bool(feat_raw.get("math_png_rendering", True)),
        max_math_images_per_reply=int(feat_raw.get("max_math_images_per_reply", 4)),
    )

    mem_raw = _require_section(raw, "memory")
    memory_cfg = MemoryConfig(
        max_turns=int(mem_raw.get("max_turns", 12)),
        summarize_after_turns=int(mem_raw.get("summarize_after_turns", 16)),
        summary_max_tokens=int(mem_raw.get("summary_max_tokens", 250)),
    )

    med_raw = _require_section(raw, "media")
    media_cfg = MediaConfig(
        telegram_max_download_bytes=int(med_raw.get("telegram_max_download_bytes", 20 * 1024 * 1024)),
        inline_max_bytes=int(med_raw.get("inline_max_bytes", 4 * 1024 * 1024)),
        max_zip_files=int(med_raw.get("max_zip_files", 25)),
        max_zip_uncompressed_bytes=int(med_raw.get("max_zip_uncompressed_bytes", 10 * 1024 * 1024)),
        max_extracted_text_chars=int(med_raw.get("max_extracted_text_chars", 40000)),
        pending_media_ttl_sec=int(med_raw.get("pending_media_ttl_sec", 900)),
    )

    models_raw = _require_section(raw, "models")
    models: dict[str, ModelSpec] = {}
    for model_name, m_data in models_raw.items():
        if not isinstance(m_data, dict):
            raise ConfigError(f"Model entry '{model_name}' must be a mapping")
        spec = ModelSpec(
            name=str(model_name),
            free_tier=bool(m_data.get("free_tier", False)),
            rpm=int(m_data.get("rpm", 5)),
            tpm=int(m_data.get("tpm", 250000)),
            rpd=int(m_data.get("rpd", 50)),
            max_output_tokens=int(m_data.get("max_output_tokens", 4096)),
            supports_vision=bool(m_data.get("supports_vision", True)),
            supports_audio_video=bool(m_data.get("supports_audio_video", True)),
            supports_system_instruction=bool(m_data.get("supports_system_instruction", True)),
            supports_thinking=bool(m_data.get("supports_thinking", False)),
            thinking_level=m_data.get("thinking_level"),
        )
        if zero_cost_cfg.strict_free_tier:
            if not spec.free_tier:
                raise ConfigError(
                    f"Model '{model_name}' has free_tier=false while strict_free_tier=true"
                )
            if _is_paid_blocklisted(model_name, zero_cost_cfg.paid_only_blocklist):
                raise ConfigError(
                    f"Model '{model_name}' matches paid_only_blocklist while strict_free_tier=true"
                )
        models[model_name] = spec

    tiers_raw = _require_section(raw, "routing_tiers")
    routing_tiers: dict[str, tuple[str, ...]] = {}
    for tier_name, chain in tiers_raw.items():
        if not isinstance(chain, list):
            raise ConfigError(f"routing_tiers.{tier_name} must be a list of model names")
        tier_models: list[str] = []
        for m in chain:
            m_str = str(m)
            if m_str not in models:
                raise ConfigError(
                    f"routing_tiers.{tier_name} references unknown model '{m_str}'"
                )
            tier_models.append(m_str)
        routing_tiers[str(tier_name)] = tuple(tier_models)

    return AppConfig(
        secrets=secrets,
        bot=bot_cfg,
        zero_cost=zero_cost_cfg,
        fair_use=fair_use_cfg,
        features=features_cfg,
        memory=memory_cfg,
        media=media_cfg,
        models=models,
        routing_tiers=routing_tiers,
    )
