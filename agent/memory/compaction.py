"""Sliding-window + summarization context compaction.

Keeps the most recent ``window_size`` messages verbatim once uncompacted
history exceeds ``trigger_turns`` or ``max_tokens``, and folds older turns into
a concise, PII-redacted running summary. Includes:
- A deterministic, zero-network extractive summarizer (default, works offline).
- An optional Gemini-backed async summarizer with automatic deterministic fallback.
- :class:`WarRoomEventsSummarizer` and :func:`build_adk_compaction_config` to
  integrate directly with ADK's ``App(events_compaction_config=...)``.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from google.adk.apps.app import EventsCompactionConfig
from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.events.event import Event
from google.adk.events.event_actions import EventActions, EventCompaction
from google.genai import types

from agent.memory.session_store import SQLiteSessionStore
from agent.observability.logger import get_logger
from agent.observability.pii_redactor import redact_text

_logger = get_logger("memory.compaction")

SummarizerFn = Callable[[list[dict[str, Any]], str | None], str | Awaitable[str]]

_PLAYER_ID_RE = re.compile(r"\bp_\d{4}\b")
_TEAM_ID_RE = re.compile(r"\bteam_\d{2}\b")
_ACTION_ID_RE = re.compile(r"\b(?:hitl|wc|tp)_[0-9a-f]{6,16}\b")
_SIGNAL_WORDS_RE = re.compile(
    r"(?i)\b("
    r"ir|pup|out|doubtful|questionable|bye|weather|blizzard|wind"
    r"|lopsided|reject|accept|approve|approved|rejected|blocked|submitted"
    r"|pending_approval|faab|waiver|trade|drop|undroppable|prefer|win-now|rebuild"
    r")\b"
)


@dataclass(frozen=True)
class CompactionConfig:
    """Thresholds controlling sliding-window context compaction."""

    window_size: int = 8
    trigger_turns: int = 12
    max_tokens: int = 4000
    max_summary_chars: int = 2400

    def __post_init__(self) -> None:
        if self.window_size < 1:
            raise ValueError("window_size must be >= 1")
        if self.trigger_turns < self.window_size:
            raise ValueError("trigger_turns must be >= window_size")
        if self.max_tokens < 100:
            raise ValueError("max_tokens must be >= 100")

    @classmethod
    def from_env(cls) -> CompactionConfig:
        window = max(1, int(os.getenv("COMPACTION_WINDOW_SIZE", "8")))
        trigger = max(window, int(os.getenv("COMPACTION_TRIGGER_TURNS", "12")))
        max_tokens = max(100, int(os.getenv("COMPACTION_MAX_TOKENS", "4000")))
        return cls(window_size=window, trigger_turns=trigger, max_tokens=max_tokens)


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of a compaction pass."""

    compacted: bool
    summary: str | None
    kept_messages: list[dict[str, Any]]
    compacted_count: int
    estimated_tokens_before: int
    estimated_tokens_after: int


def estimate_tokens(
    messages: list[dict[str, Any]],
    summary: str | None = None,
) -> int:
    """Fast heuristic token estimate (~4 characters per token)."""
    chars = len(summary or "")
    for msg in messages:
        chars += len(str(msg.get("role", ""))) + len(str(msg.get("content", ""))) + 8
    return max(0, (chars + 3) // 4)


def deterministic_summarize(
    messages: list[dict[str, Any]],
    prior_summary: str | None = None,
    *,
    max_chars: int = 2400,
) -> str:
    """Produce a deterministic, PII-redacted extractive summary of older messages."""
    players: set[str] = set()
    teams: set[str] = set()
    actions: set[str] = set()
    bullets: list[str] = []
    seen_bullets: set[str] = set()

    def _add_bullet(line: str) -> None:
        cleaned = " ".join(redact_text(line).split())
        if not cleaned:
            return
        if len(cleaned) > 180:
            cleaned = cleaned[:177].rstrip() + "..."
        key = cleaned.lower()
        if key not in seen_bullets:
            seen_bullets.add(key)
            bullets.append(cleaned)

    if prior_summary:
        safe_prior = redact_text(prior_summary)
        players.update(_PLAYER_ID_RE.findall(safe_prior))
        teams.update(_TEAM_ID_RE.findall(safe_prior))
        actions.update(_ACTION_ID_RE.findall(safe_prior))
        for raw_line in safe_prior.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("- "):
                _add_bullet(stripped[2:])

    for msg in messages:
        role = str(msg.get("role", "unknown")).lower()
        content = redact_text(str(msg.get("content", ""))).strip()
        if not content:
            continue
        players.update(_PLAYER_ID_RE.findall(content))
        teams.update(_TEAM_ID_RE.findall(content))
        actions.update(_ACTION_ID_RE.findall(content))

        if role == "user":
            first_line = content.splitlines()[0]
            _add_bullet(f"User asked: {first_line}")
        else:
            # Keep the highest-signal sentence(s) from assistant/tool messages.
            sentences = re.split(r"(?<=[.!?])\s+|\n+", content)
            picked = 0
            for sent in sentences:
                if _SIGNAL_WORDS_RE.search(sent):
                    _add_bullet(f"Outcome: {sent}")
                    picked += 1
                    if picked >= 2:
                        break
            if picked == 0 and sentences:
                _add_bullet(f"Assistant: {sentences[0]}")

    header_parts: list[str] = []
    if teams:
        header_parts.append(f"Teams: {', '.join(sorted(teams))}")
    if players:
        header_parts.append(f"Players: {', '.join(sorted(players)[:20])}")
    if actions:
        header_parts.append(f"Action/Tx IDs: {', '.join(sorted(actions)[-10:])}")

    header = " | ".join(header_parts)
    # Keep the most recent bullets when truncating to max_chars.
    selected_bullets: list[str] = []
    budget = max_chars - (len(header) + 2 if header else 0)
    for b in reversed(bullets):
        entry = f"- {b}"
        if len(entry) + 1 <= budget:
            selected_bullets.append(entry)
            budget -= len(entry) + 1
        else:
            break
    selected_bullets.reverse()

    parts = ([header] if header else []) + selected_bullets
    result = "\n".join(parts).strip()
    return redact_text(result[:max_chars])


def make_gemini_summarizer(
    model: str | None = None,
    *,
    max_chars: int = 2400,
) -> Callable[[list[dict[str, Any]], str | None], Awaitable[str]]:
    """Create an async Gemini summarizer with deterministic offline fallback."""
    resolved_model = (
        model or os.getenv("WAR_ROOM_FAST_MODEL", "").strip() or "gemini-3.5-flash-lite"
    )

    async def _summarize(messages: list[dict[str, Any]], prior_summary: str | None) -> str:
        if not os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").lower() != "true":
            return deterministic_summarize(messages, prior_summary, max_chars=max_chars)

        transcript = "\n".join(
            f"{m.get('role', 'unknown')}: {redact_text(str(m.get('content', '')))}"
            for m in messages
        )
        prompt = (
            "Summarize this Fantasy Football War Room conversation history concisely for "
            "future turns. Preserve exact player IDs, team IDs, HITL action/claim/proposal IDs, "
            "injury/bye/weather warnings, trade verdicts, and user preferences. "
            f"Keep it under {max_chars} characters.\n\n"
            f"Prior summary:\n{redact_text(prior_summary or 'None')}\n\n"
            f"New turns to fold in:\n{transcript}"
        )
        try:
            from google import genai

            client = genai.Client()
            resp = await client.aio.models.generate_content(model=resolved_model, contents=prompt)
            text = (resp.text or "").strip()
            if text:
                return redact_text(text[:max_chars])
        except Exception as exc:
            _logger.warning(
                "LLM compaction summarizer failed; using deterministic fallback.",
                error_type=type(exc).__name__,
            )
        return deterministic_summarize(messages, prior_summary, max_chars=max_chars)

    return _summarize


class ContextCompactor:
    """Applies sliding-window + summarization compaction to message histories."""

    def __init__(
        self,
        config: CompactionConfig | None = None,
        *,
        summarizer: SummarizerFn | None = None,
    ) -> None:
        self.config = config or CompactionConfig.from_env()
        self._summarizer = summarizer

    def should_compact(
        self,
        messages: list[dict[str, Any]],
        *,
        prior_summary: str | None = None,
    ) -> bool:
        """Return True when message count or token estimate exceeds thresholds."""
        if len(messages) <= self.config.window_size:
            return False
        if len(messages) > self.config.trigger_turns:
            return True
        return estimate_tokens(messages, prior_summary) > self.config.max_tokens

    def compact_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        prior_summary: str | None = None,
    ) -> CompactionResult:
        """Synchronously compact ``messages`` (uses deterministic summarizer if async)."""
        tokens_before = estimate_tokens(messages, prior_summary)
        if not self.should_compact(messages, prior_summary=prior_summary):
            return CompactionResult(
                compacted=False,
                summary=prior_summary,
                kept_messages=list(messages),
                compacted_count=0,
                estimated_tokens_before=tokens_before,
                estimated_tokens_after=tokens_before,
            )

        older = messages[: -self.config.window_size]
        kept = list(messages[-self.config.window_size :])

        if self._summarizer is not None and not inspect.iscoroutinefunction(self._summarizer):
            raw = self._summarizer(older, prior_summary)
            summary = redact_text(str(raw))
        else:
            summary = deterministic_summarize(
                older,
                prior_summary,
                max_chars=self.config.max_summary_chars,
            )

        tokens_after = estimate_tokens(kept, summary)
        _logger.info(
            "Compacted conversation context.",
            compacted_count=len(older),
            kept_count=len(kept),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
        )
        return CompactionResult(
            compacted=True,
            summary=summary,
            kept_messages=kept,
            compacted_count=len(older),
            estimated_tokens_before=tokens_before,
            estimated_tokens_after=tokens_after,
        )

    async def acompact_messages(
        self,
        messages: list[dict[str, Any]],
        *,
        prior_summary: str | None = None,
    ) -> CompactionResult:
        """Asynchronously compact ``messages`` (supports sync or async summarizers)."""
        tokens_before = estimate_tokens(messages, prior_summary)
        if not self.should_compact(messages, prior_summary=prior_summary):
            return CompactionResult(
                compacted=False,
                summary=prior_summary,
                kept_messages=list(messages),
                compacted_count=0,
                estimated_tokens_before=tokens_before,
                estimated_tokens_after=tokens_before,
            )

        older = messages[: -self.config.window_size]
        kept = list(messages[-self.config.window_size :])

        if self._summarizer is not None:
            maybe = self._summarizer(older, prior_summary)
            raw = await maybe if inspect.isawaitable(maybe) else maybe
            summary = redact_text(str(raw))
        else:
            summary = deterministic_summarize(
                older,
                prior_summary,
                max_chars=self.config.max_summary_chars,
            )

        tokens_after = estimate_tokens(kept, summary)
        _logger.info(
            "Compacted conversation context (async).",
            compacted_count=len(older),
            kept_count=len(kept),
            tokens_before=tokens_before,
            tokens_after=tokens_after,
        )
        return CompactionResult(
            compacted=True,
            summary=summary,
            kept_messages=kept,
            compacted_count=len(older),
            estimated_tokens_before=tokens_before,
            estimated_tokens_after=tokens_after,
        )

    def compact_session(self, store: SQLiteSessionStore, session_id: str) -> CompactionResult:
        """Compact uncompacted messages in ``store`` for ``session_id`` and persist."""
        messages = store.get_messages(session_id, include_compacted=False)
        prior = store.get_summary(session_id)
        result = self.compact_messages(messages, prior_summary=prior)
        if result.compacted and result.summary is not None:
            older_ids = [int(m["id"]) for m in messages[: result.compacted_count] if "id" in m]
            store.mark_messages_compacted(session_id, older_ids, summary=result.summary)
        return result

    async def acompact_session(
        self,
        store: SQLiteSessionStore,
        session_id: str,
    ) -> CompactionResult:
        """Async wrapper around :meth:`compact_session` offloading SQLite I/O to a thread."""
        messages = await asyncio.to_thread(store.get_messages, session_id, include_compacted=False)
        prior = await asyncio.to_thread(store.get_summary, session_id)
        result = await self.acompact_messages(messages, prior_summary=prior)
        if result.compacted and result.summary is not None:
            older_ids = [int(m["id"]) for m in messages[: result.compacted_count] if "id" in m]
            await asyncio.to_thread(
                store.mark_messages_compacted,
                session_id,
                older_ids,
                summary=result.summary,
            )
        return result


class WarRoomEventsSummarizer(BaseEventsSummarizer):
    """ADK ``BaseEventsSummarizer`` backed by PII-redacted War Room compaction."""

    def __init__(self, *, summarizer: SummarizerFn | None = None, max_chars: int = 2400) -> None:
        self._summarizer = summarizer
        self._max_chars = max_chars

    async def maybe_summarize_events(self, *, events: list[Event]) -> Event | None:
        if not events:
            return None

        messages: list[dict[str, Any]] = []
        for ev in events:
            content = getattr(ev, "content", None)
            if content is None or not getattr(content, "parts", None):
                continue
            texts = [p.text for p in content.parts if getattr(p, "text", None)]
            if texts:
                role = "user" if ev.author == "user" else "assistant"
                messages.append({"role": role, "content": " ".join(texts), "agent_name": ev.author})

        if not messages:
            return None

        if self._summarizer is not None:
            maybe = self._summarizer(messages, None)
            summary_text = redact_text(str(await maybe if inspect.isawaitable(maybe) else maybe))
        else:
            summary_text = deterministic_summarize(messages, None, max_chars=self._max_chars)

        if not summary_text:
            return None

        compacted_content = types.Content(
            role="model",
            parts=[types.Part(text=f"[Compacted War Room History]\n{summary_text}")],
        )
        compaction = EventCompaction(
            start_timestamp=events[0].timestamp,
            end_timestamp=events[-1].timestamp,
            compacted_content=compacted_content,
        )
        return Event(
            author="user",
            actions=EventActions(compaction=compaction),
            invocation_id=Event.new_id(),
        )


def build_adk_compaction_config(
    *,
    compaction_interval: int = 6,
    overlap_size: int = 2,
    use_llm: bool = False,
) -> EventsCompactionConfig:
    """Build an ADK :class:`EventsCompactionConfig` using :class:`WarRoomEventsSummarizer`."""
    summarizer_fn = make_gemini_summarizer() if use_llm else None
    return EventsCompactionConfig(
        summarizer=WarRoomEventsSummarizer(summarizer=summarizer_fn),
        compaction_interval=compaction_interval,
        overlap_size=overlap_size,
    )
