"""Smart model router with cheap heuristics, fallback chains, and TTL prompt cache."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from bot.config import AppConfig
from bot.db import Database
from bot.quota import QuotaGuard


@dataclass(frozen=True)
class RoutePlan:
    tier: str
    candidates: tuple[str, ...]
    reason: str
    is_image_gen: bool = False
    checked_tokens: int = 500


_IMAGE_GEN_RE = re.compile(
    r"^\s*(?:/imagine\b|(?:draw|sketch|paint|illustrate|generate|create|make|render)\s+"
    r"(?:me\s+)?(?:an?\s+)?(?:image|picture|photo|drawing|illustration|artwork|logo|wallpaper|poster)\b)",
    re.IGNORECASE,
)

_REASONING_RE = re.compile(
    r"\b(?:prove|proof|derive|derivation|theorem|lemma|induction|integral|differentiate|derivative|"
    r"eigenvalue|eigenvector|determinant|differential\s+equation|laplace|fourier|probability|"
    r"combinatorics|bayes|optimization|simplex|dynamic\s+programming|time\s+complexity|big-o|"
    r"np-hard|traceback|stack\s*trace|segfault|deadlock|race\s+condition|memory\s+leak|"
    r"architecture\s+review|algorithm|leetcode|codeforces)\b",
    re.IGNORECASE,
)

_MATH_SYMBOL_RE = re.compile(r"(?:\$\$|\\\[|\\frac|\\int|\\sum|\\lim|∫|∑|∂|∇|√|\^2|\^3|dy/dx)")

_CODE_RE = re.compile(
    r"(?:```|\b(?:def\s+\w+|class\s+\w+|async\s+def|import\s+\w+|from\s+\w+\s+import|"
    r"function\s+\w+|const\s+\w+\s*=|let\s+\w+\s*=|SELECT\s+.+\s+FROM|CREATE\s+TABLE|"
    r"public\s+class|#include\s*<|fn\s+\w+|package\s+main|docker|kubernetes|traceback)\b)",
    re.IGNORECASE,
)


def classify_request(
    *,
    text: str,
    mode: str = "balanced",
    media_kind: str | None = None,
    has_document: bool = False,
) -> tuple[str, str]:
    """Classify request into a routing tier using zero-cost heuristics."""
    stripped = (text or "").strip()

    if _IMAGE_GEN_RE.search(stripped):
        return "image_gen", "image generation intent"

    if media_kind in {"audio", "voice", "video", "video_note", "animation"}:
        return "multimodal_av", f"multimodal {media_kind} input"

    if _REASONING_RE.search(stripped) or _MATH_SYMBOL_RE.search(stripped):
        return "reasoning", "math, proof, or complex debugging heuristic"

    if media_kind in {"photo", "image"}:
        return "standard", "image understanding input"

    if has_document:
        return "standard", "document attachment"

    if mode == "coder" and (len(stripped) > 120 or _CODE_RE.search(stripped)):
        return "standard", "coder mode technical prompt"

    if _CODE_RE.search(stripped) or len(stripped) > 450:
        return "standard", "code or long-form prompt"

    return "light", "casual chat / short answer"


class SmartRouter:
    """Selects free-tier models along a fallback chain respecting capabilities & quota."""

    def __init__(self, config: AppConfig, db: Database, quota: QuotaGuard) -> None:
        self.config = config
        self.db = db
        self.quota = quota

    async def route(
        self,
        *,
        text: str,
        mode: str = "balanced",
        media_kind: str | None = None,
        has_document: bool = False,
        estimated_tokens: int = 500,
    ) -> RoutePlan:
        tier, reason = classify_request(
            text=text,
            mode=mode,
            media_kind=media_kind,
            has_document=has_document,
        )

        if tier == "image_gen":
            chain = self.config.routing_tiers.get("image_gen", ())
            return RoutePlan(tier="image_gen", candidates=chain, reason=reason, is_image_gen=True)

        requires_vision = media_kind in {"photo", "image"}
        requires_av = media_kind in {"audio", "voice", "video", "video_note", "animation"}

        raw_chain = list(self.config.routing_tiers.get(tier, ()))
        # Ensure we always have a broad fallback tail if primary tier is exhausted
        for extra_tier in ("standard", "light"):
            for m in self.config.routing_tiers.get(extra_tier, ()):
                if m not in raw_chain:
                    raw_chain.append(m)

        capable: list[str] = []
        for model_name in raw_chain:
            spec = self.config.models.get(model_name)
            if spec is None:
                continue
            if requires_vision and not spec.supports_vision:
                continue
            if requires_av and not spec.supports_audio_video:
                continue
            capable.append(model_name)

        eligible = await self.quota.filter_available_models(
            capable, estimated_tokens=estimated_tokens
        )
        return RoutePlan(
            tier=tier,
            candidates=tuple(eligible),
            reason=reason,
            checked_tokens=estimated_tokens,
        )

    @staticmethod
    def make_cache_key(*, prompt: str, mode: str) -> str:
        normalized = " ".join(prompt.strip().lower().split())
        payload = f"{mode}|{normalized}".encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    async def get_cached(self, *, prompt: str, mode: str) -> tuple[str, str] | None:
        ttl = self.config.features.prompt_cache_ttl_sec
        if ttl <= 0 or not prompt.strip():
            return None
        key = self.make_cache_key(prompt=prompt, mode=mode)
        return await self.db.get_cached_response(key, ttl)

    async def set_cached(self, *, prompt: str, mode: str, model: str, response_text: str) -> None:
        ttl = self.config.features.prompt_cache_ttl_sec
        if ttl <= 0 or not prompt.strip() or not response_text.strip():
            return
        key = self.make_cache_key(prompt=prompt, mode=mode)
        await self.db.set_cached_response(key, model, response_text)
