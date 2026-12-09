"""Per-chat SQLite conversation memory with automatic light-model summarization."""

from __future__ import annotations

import logging
from typing import Any

from google.genai import types

from bot.config import AppConfig
from bot.db import Database
from bot.gemini_client import AllModelsExhaustedError, GeminiClient
from bot.router import SmartRouter
from bot.safety import redact_secrets

logger = logging.getLogger(__name__)


class MemoryManager:
    """Manages recent chat turns and rolling context summaries."""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        router: SmartRouter,
        gemini: GeminiClient,
    ) -> None:
        self.config = config
        self.db = db
        self.router = router
        self.gemini = gemini

    async def get_context(self, chat_id: int) -> tuple[str, list[types.Content]]:
        """Return (rolling_summary, recent_gemini_contents) for a chat."""
        summary, recent = await self.db.get_chat_context_snapshot(
            chat_id, self.config.memory.max_turns
        )

        contents: list[types.Content] = []
        for row in recent:
            role = "model" if row["role"] == "model" else "user"
            text = str(row["content"])
            if not text:
                continue
            contents.append(
                types.Content(role=role, parts=[types.Part.from_text(text=text)])
            )
        return summary, contents

    async def record_exchange(
        self,
        *,
        chat_id: int,
        user_id: int | None,
        user_text: str,
        model_text: str,
    ) -> None:
        """Persist user & assistant turns and compact older turns if threshold exceeded."""
        if user_text.strip():
            await self.db.add_turn(chat_id, "user", user_text.strip(), user_id=user_id)
        if model_text.strip():
            await self.db.add_turn(chat_id, "model", model_text.strip(), user_id=None)

        await self._maybe_summarize(chat_id)

    async def _maybe_summarize(self, chat_id: int) -> None:
        turns = await self.db.get_turns(chat_id)
        if len(turns) <= self.config.memory.summarize_after_turns:
            return

        keep_count = self.config.memory.max_turns
        if len(turns) <= keep_count:
            return

        to_compact = turns[:-keep_count]
        first_keep_id = int(turns[-keep_count]["id"])
        existing_summary = await self.db.get_chat_summary(chat_id)

        transcript_lines = []
        for t in to_compact:
            speaker = "Assistant" if t["role"] == "model" else "User"
            transcript_lines.append(f"{speaker}: {t['content']}")
        transcript = "\n".join(transcript_lines)

        prompt = (
            "Summarize this conversation concisely so future replies retain key facts, "
            "user preferences, decisions, and open tasks. Keep it under 150 words.\n\n"
        )
        if existing_summary:
            prompt += f"Previous summary:\n{existing_summary}\n\n"
        prompt += f"New messages to fold in:\n{transcript}"

        try:
            plan = await self.router.route(text="summarize", estimated_tokens=max(300, len(prompt) // 4))
            if not plan.candidates:
                return
            result = await self.gemini.generate_with_fallback(
                candidate_models=plan.candidates,
                contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
                system_prompt="You are a concise conversation summarizer. Output plain text only.",
                max_output_tokens=self.config.memory.summary_max_tokens,
            )
            if result.text:
                await self.db.set_chat_summary(chat_id, result.text)
                await self.db.delete_turns_before_id(chat_id, first_keep_id)
        except AllModelsExhaustedError:
            logger.debug("Skipping auto-summarization for chat %s (quota tight)", chat_id)
        except Exception as exc:
            logger.warning(
                "Auto-summarization failed for chat %s: %s",
                chat_id,
                redact_secrets(str(exc), self.config.secrets.secret_values()),
            )
