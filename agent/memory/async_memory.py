"""Non-blocking background memory consolidation using ``asyncio.create_task``.

After each user turn, :class:`AsyncMemoryConsolidator` schedules a detached,
tracked background task that:
1. Extracts durable manager preferences (strategy, risk tolerance, FAAB style,
   injury avoidance, target positions, untouchable players) and outcome notes.
2. Scrubs PII and persists them to :class:`SQLiteSessionStore` via
   ``asyncio.to_thread`` so the event loop is never blocked by SQLite I/O.
3. Runs :class:`ContextCompactor` when the session exceeds compaction thresholds.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.plugins import BasePlugin
from google.genai import types

from agent.memory.compaction import ContextCompactor
from agent.memory.session_store import SQLiteSessionStore, get_session_store
from agent.observability.logger import get_logger
from agent.observability.pii_redactor import redact_text
from agent.observability.tracing import set_span_attributes, start_span

_logger = get_logger("memory.async")

PreferenceExtractor = Callable[
    [list[dict[str, Any]]],
    Awaitable[tuple[dict[str, tuple[Any, float]], list[tuple[str, str]]]],
]

_WIN_NOW_RE = re.compile(r"(?i)\b(win[- ]now|contend(?:er|ing)|championship push|all[- ]in this (?:year|season))\b")
_REBUILD_RE = re.compile(r"(?i)\b(rebuild(?:ing)?|tank(?:ing)?|play(?:ing)? for next (?:year|season)|youth movement)\b")
_RISK_LOW_RE = re.compile(r"(?i)\b(risk[- ]averse|safe floor|high floor|low risk|conservative(?:ly)?|avoid risk)\b")
_RISK_HIGH_RE = re.compile(r"(?i)\b(high[- ]upside|boom[- ]or[- ]bust|swing for the fences|aggressive(?:ly)?|ceiling play)\b")
_FAAB_LOW_RE = re.compile(r"(?i)\b(save (?:my )?faab|stingy with faab|conservative (?:with )?faab|keep bids? low|low faab)\b")
_FAAB_HIGH_RE = re.compile(r"(?i)\b(spend (?:my )?faab|aggressive (?:with )?faab|blow (?:my )?faab|empty the faab|bid big)\b")
_AVOID_INJ_RE = re.compile(r"(?i)\b(avoid injured|no injury[- ]prone|healthy players only|stay away from injured)\b")
_NEED_POS_RE = re.compile(
    r"(?i)\b(?:need|looking for|target(?:ing)?|upgrade at|short on)\s+(?:a\s+|an\s+|another\s+|more\s+|some\s+)?(QB|RB|WR|TE|K|DEF)s?\b"
)
_UNTOUCHABLE_ID_RE = re.compile(
    r"(?i)\b(?:never trade|do not trade|don't trade|untouchable[:\s]+|keep)\s+(p_\d{4})\b"
)
_UNTOUCHABLE_NAME_RE = re.compile(
    r"\b(?:[Nn]ever trade|[Dd]o not trade|[Dd]on't trade)\s+([A-Z][a-z]+\s+[A-Z][a-z]+)\b"
)
_OUTCOME_ID_RE = re.compile(r"\b((?:wc|tp|hitl)_[0-9a-f]{6,16})\b")
_OUTCOME_STATE_RE = re.compile(
    r"(?i)\b(submitted|pending_approval|blocked_by_policy|rejected|approved|LOPSIDED_REJECT)\b"
)


def extract_preferences_and_notes(
    messages: list[dict[str, Any]],
) -> tuple[dict[str, tuple[Any, float]], list[tuple[str, str]]]:
    """Deterministically extract ``(preferences, notes)`` from conversation turns.

    Returns:
        - ``preferences``: mapping of ``pref_key -> (value, confidence)``.
        - ``notes``: list of ``(category, note_text)`` tuples.
    """
    prefs: dict[str, tuple[Any, float]] = {}
    notes: list[tuple[str, str]] = []
    target_positions: list[str] = []
    untouchables: list[str] = []

    for msg in messages:
        role = str(msg.get("role", "")).lower()
        content = redact_text(str(msg.get("content", ""))).strip()
        if not content:
            continue

        if role == "user":
            if _WIN_NOW_RE.search(content):
                prefs["strategy"] = ("win_now", 0.85)
            elif _REBUILD_RE.search(content):
                prefs["strategy"] = ("rebuild", 0.85)

            if _FAAB_LOW_RE.search(content):
                prefs["faab_style"] = ("conservative", 0.85)
            elif _FAAB_HIGH_RE.search(content):
                prefs["faab_style"] = ("aggressive", 0.85)

            if _RISK_LOW_RE.search(content):
                prefs["risk_tolerance"] = ("conservative", 0.8)
            elif _RISK_HIGH_RE.search(content):
                prefs["risk_tolerance"] = ("aggressive", 0.8)

            if _AVOID_INJ_RE.search(content):
                prefs["injury_preference"] = ("avoid_injured", 0.9)

            for match in _NEED_POS_RE.findall(content):
                pos = match.upper()
                if pos not in target_positions:
                    target_positions.append(pos)

            for pid in _UNTOUCHABLE_ID_RE.findall(content):
                if pid not in untouchables:
                    untouchables.append(pid)
            for name in _UNTOUCHABLE_NAME_RE.findall(content):
                if name not in untouchables:
                    untouchables.append(name)

        elif role in {"assistant", "model"}:
            ids = _OUTCOME_ID_RE.findall(content)
            states = _OUTCOME_STATE_RE.findall(content)
            if ids or states:
                snippet = " ".join(content.split())
                if len(snippet) > 200:
                    snippet = snippet[:197].rstrip() + "..."
                category = "transaction" if ids else "decision"
                notes.append((category, snippet))

    if target_positions:
        prefs["target_positions"] = (target_positions, 0.75)
    if untouchables:
        prefs["untouchable_players"] = (untouchables, 0.9)

    return prefs, notes


class AsyncMemoryConsolidator:
    """Schedules and tracks non-blocking ``asyncio.create_task`` memory writes."""

    def __init__(
        self,
        store: SQLiteSessionStore | None = None,
        *,
        compactor: ContextCompactor | None = None,
        extractor: PreferenceExtractor | None = None,
    ) -> None:
        self._store = store
        self.compactor = compactor or ContextCompactor()
        self._extractor = extractor
        self._tasks: set[asyncio.Task[dict[str, Any]]] = set()

    @property
    def store(self) -> SQLiteSessionStore:
        return self._store if self._store is not None else get_session_store()

    @property
    def pending_count(self) -> int:
        """Number of currently running background consolidation tasks."""
        return len(self._tasks)

    async def consolidate_now(
        self,
        *,
        user_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
        persist_messages: bool = False,
    ) -> dict[str, Any]:
        """Execute preference extraction, note storage, and compaction asynchronously."""
        with start_span(
            "memory.consolidate",
            kind_label="memory",
            attributes={
                "war_room.user_id": user_id,
                "war_room.session_id": session_id,
                "war_room.message_count": len(messages),
            },
        ) as span:
            async with _logger.aoperation(
                "consolidate_memory",
                actor="async_memory",
                inputs={"user_id": user_id, "message_count": len(messages)},
                session_id=session_id,
            ) as op:
                store = self.store
                await asyncio.to_thread(store.ensure_session, session_id, user_id=user_id)

                if persist_messages:
                    for msg in messages:
                        content = str(msg.get("content", "")).strip()
                        if not content:
                            continue
                        await asyncio.to_thread(
                            store.append_message,
                            session_id,
                            role=str(msg.get("role", "user")),
                            content=content,
                            user_id=user_id,
                            agent_name=msg.get("agent_name"),
                        )

                if self._extractor is not None:
                    prefs, notes = await self._extractor(messages)
                else:
                    prefs, notes = extract_preferences_and_notes(messages)

                # Merge list-valued preferences (untouchables / target_positions) with existing.
                existing_prefs = await asyncio.to_thread(store.get_preferences, user_id)
                for key, (val, conf) in prefs.items():
                    if isinstance(val, list) and isinstance(existing_prefs.get(key), list):
                        merged = list(dict.fromkeys([*existing_prefs[key], *val]))
                        val = merged
                    await asyncio.to_thread(
                        store.set_preference,
                        user_id,
                        key,
                        val,
                        confidence=conf,
                        source_session_id=session_id,
                    )

                for category, note in notes:
                    await asyncio.to_thread(
                        store.add_memory_note,
                        user_id,
                        note,
                        category=category,
                        session_id=session_id,
                    )

                compaction = await self.compactor.acompact_session(store, session_id)
                summary = {
                    "preferences_updated": sorted(prefs.keys()),
                    "notes_recorded": len(notes),
                    "compacted": compaction.compacted,
                    "compacted_count": compaction.compacted_count,
                }
                op.outputs = summary
                set_span_attributes(
                    span,
                    {
                        "war_room.memory.prefs_updated": len(prefs),
                        "war_room.memory.notes_recorded": len(notes),
                        "war_room.memory.compacted": compaction.compacted,
                    },
                )
                return summary

    def schedule_consolidation(
        self,
        *,
        user_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
        persist_messages: bool = False,
    ) -> asyncio.Task[dict[str, Any]]:
        """Fire-and-forget consolidation via ``asyncio.create_task`` without blocking the caller."""
        snapshot = [dict(m) for m in messages]
        task = asyncio.create_task(
            self.consolidate_now(
                user_id=user_id,
                session_id=session_id,
                messages=snapshot,
                persist_messages=persist_messages,
            ),
            name=f"war_room_memory_{session_id}",
        )
        self._tasks.add(task)

        def _on_done(done_task: asyncio.Task[dict[str, Any]]) -> None:
            self._tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                _logger.warning(
                    "Background memory consolidation failed (non-fatal).",
                    session_id=session_id,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )

        task.add_done_callback(_on_done)
        return task

    async def flush(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        """Wait for all currently scheduled consolidation tasks to finish."""
        if not self._tasks:
            return []
        pending = list(self._tasks)
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        results: list[dict[str, Any]] = []
        for t in done:
            if not t.cancelled() and t.exception() is None:
                results.append(t.result())
        for t in still_pending:
            t.cancel()
        return results


class MemoryConsolidationPlugin(BasePlugin):
    """ADK plugin that hydrates user memory before runs and consolidates async after runs."""

    def __init__(
        self,
        consolidator: AsyncMemoryConsolidator | None = None,
        *,
        root_agent_name: str = "war_room_coordinator",
        name: str = "war_room_memory",
    ) -> None:
        super().__init__(name=name)
        self.consolidator = consolidator or AsyncMemoryConsolidator()
        self._root_agent_name = root_agent_name
        self._seen_event_counts: dict[str, int] = {}

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        if agent.name != self._root_agent_name:
            return None
        session = getattr(callback_context, "session", None)
        session_id = getattr(session, "id", None)
        user_id = getattr(callback_context, "user_id", None) or getattr(session, "user_id", None) or "default_user"
        try:
            ctx_block = await asyncio.to_thread(
                self.consolidator.store.build_user_context_block,
                user_id,
                session_id=session_id,
            )
            callback_context.state["user_memory_context"] = ctx_block
        except Exception as exc:
            _logger.warning(
                "Failed to hydrate user_memory_context (continuing without it).",
                error_type=type(exc).__name__,
            )
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        session = getattr(invocation_context, "session", None)
        if session is None:
            return
        session_id = getattr(session, "id", None) or "default"
        user_id = getattr(session, "user_id", None) or "default_user"
        events = list(getattr(session, "events", None) or [])
        start_idx = self._seen_event_counts.get(session_id, 0)
        new_events = events[start_idx:]
        self._seen_event_counts[session_id] = len(events)

        messages: list[dict[str, Any]] = []
        for ev in new_events:
            content = getattr(ev, "content", None)
            if content is None or not getattr(content, "parts", None):
                continue
            texts = [p.text for p in content.parts if getattr(p, "text", None)]
            if texts:
                role = "user" if ev.author == "user" else "assistant"
                messages.append(
                    {"role": role, "content": " ".join(texts), "agent_name": ev.author}
                )

        if messages:
            self.consolidator.schedule_consolidation(
                user_id=user_id,
                session_id=session_id,
                messages=messages,
                persist_messages=True,
            )

    async def close(self) -> None:
        await self.consolidator.flush(timeout=3.0)
