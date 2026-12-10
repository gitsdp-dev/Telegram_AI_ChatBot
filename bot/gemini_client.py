"""Official google-genai async wrapper with streaming, File API, and safe 429 fallback."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from bot.config import AppConfig, ModelSpec
from bot.quota import QuotaGuard
from bot.safety import redact_secrets

logger = logging.getLogger(__name__)


class AllModelsExhaustedError(RuntimeError):
    """Raised when no free-tier model in the fallback chain can serve the request."""


@dataclass(frozen=True)
class GenerationResult:
    text: str
    model: str
    total_tokens: int


def _is_rate_limit_error(exc: Exception) -> bool:
    code = getattr(exc, "code", None)
    if code == 429:
        return True
    status = getattr(exc, "status", None)
    if status == "RESOURCE_EXHAUSTED":
        return True
    msg = str(exc).upper()
    return "429" in msg or "RESOURCE_EXHAUSTED" in msg or "QUOTA" in msg


def _is_transient_server_error(exc: Exception) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in (500, 502, 503, 504):
        return True
    msg = str(exc).upper()
    return any(s in msg for s in ("503", "UNAVAILABLE", "TIMEOUT", "DEADLINE_EXCEEDED"))


class GeminiClient:
    """Async Gemini API client strictly bound to configured free-tier models."""

    def __init__(self, config: AppConfig, quota: QuotaGuard) -> None:
        self.config = config
        self.quota = quota
        self._client = genai.Client(api_key=config.secrets.gemini_api_key)

    def _build_config(
        self,
        spec: ModelSpec,
        system_prompt: str,
        max_output_tokens: int | None = None,
        thinking_override: str | None = None,
    ) -> tuple[types.GenerateContentConfig, str | None]:
        kwargs: dict[str, Any] = {
            "max_output_tokens": max_output_tokens or spec.max_output_tokens,
        }
        try:
            kwargs["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(
                disable=True
            )
        except Exception:
            pass
        prepend_system: str | None = None
        if system_prompt:
            if spec.supports_system_instruction:
                kwargs["system_instruction"] = system_prompt
            else:
                prepend_system = system_prompt

        effective_thinking = thinking_override or spec.thinking_level
        if spec.supports_thinking and effective_thinking:
            try:
                kwargs["thinking_config"] = types.ThinkingConfig(
                    thinking_level=effective_thinking
                )
            except Exception:
                # Graceful fallback if SDK expects enum/different field
                pass

        return types.GenerateContentConfig(**kwargs), prepend_system

    @staticmethod
    def _prepare_contents(contents: list[Any], prepend_system: str | None) -> list[Any]:
        if not prepend_system:
            return contents
        # Prepend system instruction for models like Gemma that disallow system_instruction
        patched = list(contents)
        system_msg = types.Content(
            role="user",
            parts=[types.Part.from_text(text=f"[Instructions]\n{prepend_system}")],
        )
        ack_msg = types.Content(
            role="model",
            parts=[types.Part.from_text(text="Understood. I will follow these instructions.")],
        )
        return [system_msg, ack_msg, *patched]

    async def estimate_tokens(self, model_name: str, contents: list[Any]) -> int:
        """Fast local token estimate; only calls count_tokens API for very large inputs."""
        chars = 0
        has_large_media = False
        for item in contents:
            if isinstance(item, str):
                chars += len(item)
            elif hasattr(item, "parts") and item.parts:
                for p in item.parts:
                    if getattr(p, "text", None):
                        chars += len(p.text)
                    else:
                        has_large_media = True
                        chars += 1500
            else:
                has_large_media = True
                chars += 1500

        local_est = max(100, chars // 4)
        # Skip network round-trip (~300-500ms saved) unless payload is large enough to approach TPM cap
        if not has_large_media and local_est < 10000:
            return local_est

        try:
            resp = await self._client.aio.models.count_tokens(
                model=model_name,
                contents=contents,
            )
            total = getattr(resp, "total_tokens", None)
            if isinstance(total, int) and total > 0:
                return total
        except Exception:
            pass
        return local_est

    async def generate_with_fallback(
        self,
        *,
        candidate_models: tuple[str, ...],
        contents: list[Any],
        system_prompt: str = "",
        on_text_chunk: Callable[[str], Awaitable[None]] | None = None,
        max_output_tokens: int | None = None,
        prechecked_tokens: int | None = None,
        defer_usage_record: bool = False,
        request_timeout_sec: float = 25.0,
        thinking_override: str | None = None,
    ) -> GenerationResult:
        """Try candidate models in order with bounded 429 exponential backoff (max 2 retries)."""
        if not candidate_models:
            raise AllModelsExhaustedError("No candidate models available within quota")

        last_error: Exception | None = None
        max_retries = min(2, self.config.zero_cost.max_429_retries)
        total_candidates = len(candidate_models)

        for idx, model_name in enumerate(candidate_models):
            permitted, perm_reason = self.quota.is_model_permitted(model_name)
            if not permitted:
                logger.warning("Blocked model %s: %s", model_name, perm_reason)
                continue

            if self.quota._is_in_cooldown(model_name, time.time()):
                logger.info("Skipping %s (temporary cooldown)", model_name)
                continue

            spec = self.config.models[model_name]
            gen_cfg, prepend_sys = self._build_config(
                spec, system_prompt, max_output_tokens, thinking_override=thinking_override
            )
            prepared_contents = self._prepare_contents(contents, prepend_sys)
            est_tokens = await self.estimate_tokens(model_name, prepared_contents)

            # Skip redundant DB round-trip when SmartRouter just checked >= est_tokens
            if prechecked_tokens is None or est_tokens > prechecked_tokens:
                decision = await self.quota.check_model_available(
                    model_name, estimated_tokens=est_tokens
                )
                if not decision.allowed:
                    logger.info("Skipping %s due to quota guard: %s", model_name, decision.reason)
                    continue

            has_fallback = idx < (total_candidates - 1)
            for attempt in range(max_retries + 1):
                try:
                    full_text, actual_tokens = await asyncio.wait_for(
                        self._invoke_model(
                            model_name=model_name,
                            contents=prepared_contents,
                            gen_cfg=gen_cfg,
                            on_text_chunk=on_text_chunk,
                        ),
                        timeout=request_timeout_sec,
                    )
                    total_tokens = actual_tokens if actual_tokens > 0 else (est_tokens + max(1, len(full_text) // 4))
                    if not defer_usage_record:
                        await self.quota.record_model_usage(model_name, total_tokens)
                    return GenerationResult(
                        text=full_text,
                        model=model_name,
                        total_tokens=total_tokens,
                    )
                except (genai_errors.APIError, Exception) as exc:
                    last_error = exc
                    safe_msg = redact_secrets(str(exc), self.config.secrets.secret_values())
                    if _is_rate_limit_error(exc):
                        if attempt < max_retries:
                            delay = min(
                                self.config.zero_cost.backoff_max_sec,
                                self.config.zero_cost.backoff_base_sec * (2**attempt)
                                + random.uniform(0.1, 0.6),
                            )
                            logger.warning(
                                "429 on %s (attempt %d/%d), backing off %.2fs: %s",
                                model_name,
                                attempt + 1,
                                max_retries,
                                delay,
                                safe_msg,
                            )
                            await asyncio.sleep(delay)
                            continue
                        logger.warning(
                            "429 persisted on %s after %d retries; putting on cooldown & falling back",
                            model_name,
                            max_retries,
                        )
                        self.quota.set_model_cooldown(model_name, seconds=65.0)
                        break
                    if _is_transient_server_error(exc):
                        self.quota.set_model_cooldown(model_name, seconds=30.0)
                        if not has_fallback and attempt < 1:
                            await asyncio.sleep(0.3)
                            continue
                        logger.warning("Transient error on %s (%s); falling back immediately", model_name, safe_msg)
                        break
                    logger.warning("Model %s failed (%s); falling back", model_name, safe_msg)
                    break

        raise AllModelsExhaustedError(
            redact_secrets(str(last_error or "All free-tier models exhausted"), self.config.secrets.secret_values())
        )

    async def _invoke_model(
        self,
        *,
        model_name: str,
        contents: list[Any],
        gen_cfg: types.GenerateContentConfig,
        on_text_chunk: Callable[[str], Awaitable[None]] | None,
    ) -> tuple[str, int]:
        if on_text_chunk is not None:
            chunks: list[str] = []
            total_tokens = 0
            stream = await self._client.aio.models.generate_content_stream(
                model=model_name,
                contents=contents,
                config=gen_cfg,
            )
            async for chunk in stream:
                piece = getattr(chunk, "text", None) or ""
                if piece:
                    chunks.append(piece)
                    await on_text_chunk("".join(chunks))
                usage = getattr(chunk, "usage_metadata", None)
                if usage and getattr(usage, "total_token_count", None):
                    total_tokens = int(usage.total_token_count)
            return "".join(chunks).strip(), total_tokens

        resp = await self._client.aio.models.generate_content(
            model=model_name,
            contents=contents,
            config=gen_cfg,
        )
        text = (getattr(resp, "text", None) or "").strip()
        usage = getattr(resp, "usage_metadata", None)
        total_tokens = int(getattr(usage, "total_token_count", 0) or 0) if usage else 0
        return text, total_tokens

    async def upload_file_and_wait(self, file_path: str | Path, mime_type: str | None = None) -> Any:
        """Upload a larger media/PDF file via Gemini File API and wait until ACTIVE."""
        upload_cfg: dict[str, Any] = {}
        if mime_type:
            upload_cfg["mime_type"] = mime_type
        uploaded = await self._client.aio.files.upload(
            file=str(file_path),
            config=types.UploadFileConfig(**upload_cfg) if upload_cfg else None,
        )
        # Poll up to ~45s for video/audio processing
        for _ in range(30):
            state_name = getattr(getattr(uploaded, "state", None), "name", None) or str(
                getattr(uploaded, "state", "")
            )
            if "ACTIVE" in state_name.upper() or state_name == "":
                return uploaded
            if "FAILED" in state_name.upper():
                raise RuntimeError("Gemini File API failed to process uploaded file")
            await asyncio.sleep(1.5)
            uploaded = await self._client.aio.files.get(name=uploaded.name)
        return uploaded

    async def delete_uploaded_file(self, file_obj: Any) -> None:
        """Clean up an uploaded Gemini File API resource safely."""
        name = getattr(file_obj, "name", None)
        if not name:
            return
        try:
            await self._client.aio.files.delete(name=name)
        except Exception as exc:
            logger.debug(
                "Could not delete remote file %s: %s",
                name,
                redact_secrets(str(exc), self.config.secrets.secret_values()),
            )
