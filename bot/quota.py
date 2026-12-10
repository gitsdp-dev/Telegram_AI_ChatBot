"""Quota Guard (RPM, TPM, RPD @ 85%, PT midnight reset, fair-use) backed by SQLite or Postgres."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bot.config import AppConfig, ModelSpec
from bot.db import Database


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str
    used_rpm: int = 0
    cap_rpm: int = 0
    used_tpm: int = 0
    cap_tpm: int = 0
    used_rpd: int = 0
    cap_rpd: int = 0


@dataclass(frozen=True)
class FairUseDecision:
    allowed: bool
    reason: str
    hourly_used: int = 0
    hourly_cap: int = 0
    daily_used: int = 0
    daily_cap: int = 0


def _safe_cap(limit: int, threshold: float) -> int:
    if limit <= 0:
        return 0
    capped = math.floor(limit * threshold)
    return capped if capped >= 1 else 1


class QuotaGuard:
    """Tracks model RPM/TPM/RPD and per-user fair-use quotas."""

    def __init__(self, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config
        self._tz = ZoneInfo(config.zero_cost.reset_timezone)
        self._cooldowns: dict[str, float] = {}

    def current_pt_date(self, now: float | None = None) -> str:
        dt = datetime.fromtimestamp(now if now is not None else time.time(), tz=self._tz)
        return dt.strftime("%Y-%m-%d")

    def time_until_pt_reset(self, now: float | None = None) -> timedelta:
        dt = datetime.fromtimestamp(now if now is not None else time.time(), tz=self._tz)
        next_midnight = (dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return next_midnight - dt

    def set_model_cooldown(self, model_name: str, seconds: float = 60.0) -> None:
        self._cooldowns[model_name] = time.time() + max(5.0, seconds)

    def _is_in_cooldown(self, model_name: str, now: float) -> bool:
        until = self._cooldowns.get(model_name)
        if until is None:
            return False
        if now >= until:
            self._cooldowns.pop(model_name, None)
            return False
        return True

    def is_model_permitted(self, model_name: str) -> tuple[bool, str]:
        """Enforce zero-cost strict free-tier allowlist & paid blocklist."""
        spec = self.config.models.get(model_name)
        if spec is None:
            return False, f"Unknown model '{model_name}'"
        if self.config.zero_cost.strict_free_tier:
            if not spec.free_tier:
                return False, f"Model '{model_name}' is not marked free_tier=true"
            lowered = model_name.lower()
            if any(b.lower() in lowered for b in self.config.zero_cost.paid_only_blocklist):
                return False, f"Model '{model_name}' is on paid_only_blocklist"
        return True, "ok"

    def _evaluate_model_decision(
        self,
        model_name: str,
        *,
        used_rpm: int,
        used_tpm: int,
        used_rpd: int,
        estimated_tokens: int,
    ) -> QuotaDecision:
        spec: ModelSpec = self.config.models[model_name]
        threshold = self.config.zero_cost.safety_threshold

        cap_rpm = _safe_cap(spec.rpm, threshold)
        cap_tpm = _safe_cap(spec.tpm, threshold)
        cap_rpd = _safe_cap(spec.rpd, threshold)

        if used_rpm + 1 > cap_rpm:
            return QuotaDecision(
                allowed=False,
                reason=f"RPM threshold reached ({used_rpm}/{cap_rpm})",
                used_rpm=used_rpm,
                cap_rpm=cap_rpm,
                used_tpm=used_tpm,
                cap_tpm=cap_tpm,
                used_rpd=used_rpd,
                cap_rpd=cap_rpd,
            )

        if used_tpm + max(0, estimated_tokens) > cap_tpm:
            return QuotaDecision(
                allowed=False,
                reason=f"TPM threshold reached ({used_tpm}+{estimated_tokens}/{cap_tpm})",
                used_rpm=used_rpm,
                cap_rpm=cap_rpm,
                used_tpm=used_tpm,
                cap_tpm=cap_tpm,
                used_rpd=used_rpd,
                cap_rpd=cap_rpd,
            )

        if used_rpd + 1 > cap_rpd:
            return QuotaDecision(
                allowed=False,
                reason=f"RPD threshold reached ({used_rpd}/{cap_rpd})",
                used_rpm=used_rpm,
                cap_rpm=cap_rpm,
                used_tpm=used_tpm,
                cap_tpm=cap_tpm,
                used_rpd=used_rpd,
                cap_rpd=cap_rpd,
            )

        return QuotaDecision(
            allowed=True,
            reason="ok",
            used_rpm=used_rpm,
            cap_rpm=cap_rpm,
            used_tpm=used_tpm,
            cap_tpm=cap_tpm,
            used_rpd=used_rpd,
            cap_rpd=cap_rpd,
        )

    async def filter_available_models(
        self,
        model_names: list[str],
        estimated_tokens: int = 500,
        *,
        now: float | None = None,
    ) -> list[str]:
        """Filter candidate models in ONE single DB round-trip."""
        now_ts = now if now is not None else time.time()
        pre_filtered = [
            m
            for m in model_names
            if self.is_model_permitted(m)[0] and not self._is_in_cooldown(m, now_ts)
        ]
        if not pre_filtered:
            return []

        snapshot = await self.db.get_models_usage_snapshot(
            now_ts - 60.0, self.current_pt_date(now_ts)
        )
        eligible: list[str] = []
        for model_name in pre_filtered:
            used_rpm, used_tpm, used_rpd = snapshot.get(model_name, (0, 0, 0))
            if self._evaluate_model_decision(
                model_name,
                used_rpm=used_rpm,
                used_tpm=used_tpm,
                used_rpd=used_rpd,
                estimated_tokens=estimated_tokens,
            ).allowed:
                eligible.append(model_name)
        return eligible

    async def check_model_available(
        self,
        model_name: str,
        estimated_tokens: int = 500,
        *,
        now: float | None = None,
    ) -> QuotaDecision:
        now_ts = now if now is not None else time.time()
        permitted, perm_reason = self.is_model_permitted(model_name)
        if not permitted:
            return QuotaDecision(allowed=False, reason=perm_reason)

        if self._is_in_cooldown(model_name, now_ts):
            return QuotaDecision(allowed=False, reason="Model in temporary 429 cooldown")

        used_rpm, used_tpm, used_rpd = await self.db.get_model_usage_snapshot(
            model_name, now_ts - 60.0, self.current_pt_date(now_ts)
        )
        return self._evaluate_model_decision(
            model_name,
            used_rpm=used_rpm,
            used_tpm=used_tpm,
            used_rpd=used_rpd,
            estimated_tokens=estimated_tokens,
        )

    async def record_model_usage(
        self, model_name: str, tokens: int, *, now: float | None = None
    ) -> None:
        now_ts = now if now is not None else time.time()
        await self.db.record_model_usage_rows(
            model_name, now_ts, self.current_pt_date(now_ts), max(0, int(tokens))
        )

    async def check_user_fair_use(
        self, user_id: int, *, now: float | None = None
    ) -> FairUseDecision:
        fu = self.config.fair_use
        if fu.exempt_owner and user_id == self.config.secrets.owner_telegram_id:
            return FairUseDecision(
                allowed=True,
                reason="owner_exempt",
                hourly_used=0,
                hourly_cap=fu.messages_per_hour,
                daily_used=0,
                daily_cap=fu.messages_per_day,
            )

        now_ts = now if now is not None else time.time()
        hourly_used, daily_used = await self.db.get_user_usage_counts(
            user_id, now_ts - 3600.0, self.current_pt_date(now_ts)
        )

        if hourly_used >= fu.messages_per_hour:
            return FairUseDecision(
                allowed=False,
                reason=f"Hourly fair-use limit reached ({hourly_used}/{fu.messages_per_hour})",
                hourly_used=hourly_used,
                hourly_cap=fu.messages_per_hour,
                daily_used=daily_used,
                daily_cap=fu.messages_per_day,
            )
        if daily_used >= fu.messages_per_day:
            return FairUseDecision(
                allowed=False,
                reason=f"Daily fair-use limit reached ({daily_used}/{fu.messages_per_day})",
                hourly_used=hourly_used,
                hourly_cap=fu.messages_per_hour,
                daily_used=daily_used,
                daily_cap=fu.messages_per_day,
            )

        return FairUseDecision(
            allowed=True,
            reason="ok",
            hourly_used=hourly_used,
            hourly_cap=fu.messages_per_hour,
            daily_used=daily_used,
            daily_cap=fu.messages_per_day,
        )

    async def record_user_usage(self, user_id: int, *, now: float | None = None) -> None:
        now_ts = now if now is not None else time.time()
        await self.db.record_user_usage_row(
            user_id, now_ts, self.current_pt_date(now_ts)
        )

    async def get_quota_summary(self, *, now: float | None = None) -> list[dict[str, object]]:
        now_ts = now if now is not None else time.time()
        used_map = await self.db.get_daily_usage_map(self.current_pt_date(now_ts))
        threshold = self.config.zero_cost.safety_threshold

        summary: list[dict[str, object]] = []
        for name, spec in self.config.models.items():
            reqs, toks = used_map.get(name, (0, 0))
            cap_rpd = _safe_cap(spec.rpd, threshold)
            summary.append(
                {
                    "model": name,
                    "used_rpd": reqs,
                    "cap_rpd": cap_rpd,
                    "raw_rpd": spec.rpd,
                    "remaining_rpd": max(0, cap_rpd - reqs),
                    "tokens_today": toks,
                }
            )
        return summary
