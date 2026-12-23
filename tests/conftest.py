"""Shared pytest fixtures isolating mock data, HITL state, memory, and secrets."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

# Ensure importing `agent.agent` during test collection never triggers a live
# Secret Manager RPC or touches external APIs.
os.environ.setdefault("DATA_MODE", "mock")
os.environ["USE_SECRET_MANAGER"] = "false"
os.environ["REQUIRE_HITL"] = "true"
os.environ["ADK_NATIVE_CONFIRMATION"] = "false"

from agent.guardrails.hitl import reset_hitl_gate  # noqa: E402
from agent.memory.session_store import reset_session_store  # noqa: E402
from agent.observability.pii_redactor import clear_registered_league_ids  # noqa: E402
from agent.observability.tracing import clear_recorded_spans  # noqa: E402
from agent.tools.providers import reset_provider  # noqa: E402
from infra.secrets import clear_secret_cache  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_war_room(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Reset all in-memory singletons and force offline mock defaults per test."""
    monkeypatch.setenv("DATA_MODE", "mock")
    monkeypatch.setenv("USE_SECRET_MANAGER", "false")
    monkeypatch.setenv("REQUIRE_HITL", "true")
    monkeypatch.setenv("ADK_NATIVE_CONFIRMATION", "false")
    monkeypatch.delenv("SLEEPER_LEAGUE_ID", raising=False)

    reset_provider()
    reset_hitl_gate()
    reset_session_store()
    clear_secret_cache()
    clear_registered_league_ids()
    clear_recorded_spans()
    yield
    reset_provider()
    reset_hitl_gate()
    reset_session_store()
    clear_secret_cache()
    clear_registered_league_ids()
    clear_recorded_spans()
