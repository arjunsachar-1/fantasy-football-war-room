"""Unit tests for persistent SQLite memory, history compaction, and async consolidation."""

from __future__ import annotations

import asyncio
from pathlib import Path

from google.adk.events import Event
from google.genai import types

from agent.memory.async_memory import AsyncMemoryConsolidator
from agent.memory.compaction import (
    CompactionConfig,
    ContextCompactor,
    WarRoomEventsSummarizer,
)
from agent.memory.session_store import SQLiteSessionStore
from agent.observability.pii_redactor import REDACTED_EMAIL, REDACTED_PHONE


def test_sqlite_session_store_persists_and_redacts_pii(tmp_path: Path) -> None:
    db_path = tmp_path / "war_room_test.db"
    store = SQLiteSessionStore(db_path)
    store.set_preference("manager_01", "strategy", "win_now", confidence=0.9)
    store.add_memory_note(
        "manager_01",
        "Call me at 555-867-5309 or gm@example.com about p_0102.",
        category="strategy",
        session_id="s1",
    )
    store.append_message(
        "s1",
        role="user",
        content="Email gm@example.com when p_9004 clears waivers.",
        user_id="manager_01",
    )
    store.close()

    # Reopen from disk to verify durability.
    reopened = SQLiteSessionStore(db_path)
    try:
        assert reopened.get_preferences("manager_01")["strategy"] == "win_now"
        notes = reopened.get_memory_notes("manager_01")
        assert len(notes) == 1
        note_text = str(notes[0])
        assert "gm@example.com" not in note_text
        assert "555-867-5309" not in note_text
        assert REDACTED_EMAIL in note_text and REDACTED_PHONE in note_text

        msgs = reopened.get_messages("s1")
        assert len(msgs) == 1
        assert "gm@example.com" not in msgs[0]["content"]
        assert "p_9004" in msgs[0]["content"]
    finally:
        reopened.close()


def test_context_compactor_sliding_window_and_summary() -> None:
    compactor = ContextCompactor(
        CompactionConfig(window_size=3, trigger_turns=5, max_tokens=4000, max_summary_chars=400)
    )
    messages = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}: p_0102 note " + ("x" * 300)}
        for i in range(8)
    ]
    assert compactor.should_compact(messages) is True
    result = compactor.compact_messages(messages)
    assert result.compacted is True
    assert len(result.kept_messages) == 3
    assert result.compacted_count == 5
    assert result.summary and "p_0102" in result.summary
    assert result.estimated_tokens_after < result.estimated_tokens_before


async def test_adk_events_summarizer_redacts_pii() -> None:
    summarizer = WarRoomEventsSummarizer()
    events = [
        Event(
            author="user",
            invocation_id="inv_1",
            content=types.Content(
                role="user",
                parts=[types.Part(text="Check p_0104 and email alice@example.com")],
            ),
        ),
        Event(
            author="scout_agent",
            invocation_id="inv_1",
            content=types.Content(
                role="model",
                parts=[types.Part(text="Kieran Brooks (p_0104) is OUT for Week 9.")],
            ),
        ),
    ]
    compacted_event = await summarizer.maybe_summarize_events(events=events)
    assert compacted_event is not None
    assert compacted_event.actions.compaction is not None
    parts = compacted_event.actions.compaction.compacted_content.parts or []
    text = " ".join(p.text or "" for p in parts)
    assert "alice@example.com" not in text
    assert REDACTED_EMAIL in text
    assert "p_0104" in text


async def test_async_memory_consolidator_runs_background_task() -> None:
    store = SQLiteSessionStore(":memory:")
    compactor = ContextCompactor(CompactionConfig(window_size=2, trigger_turns=4))
    consolidator = AsyncMemoryConsolidator(store=store, compactor=compactor)
    try:
        for i in range(5):
            store.append_message("s_async", role="user", content=f"Msg {i} on p_0102", user_id="u1")

        task = consolidator.schedule_consolidation(
            user_id="u1",
            session_id="s_async",
            messages=[
                {
                    "role": "user",
                    "content": "I am in win-now mode and prefer aggressive FAAB bids.",
                }
            ],
            persist_messages=True,
        )
        assert isinstance(task, asyncio.Task)
        results = await consolidator.flush(timeout=5.0)
        assert len(results) == 1

        prefs = store.get_preferences("u1")
        assert prefs["strategy"] == "win_now"
        assert prefs["faab_style"] == "aggressive"
        assert len(store.get_messages("s_async", include_compacted=False)) <= 2
        assert store.get_summary("s_async")
    finally:
        store.close()
