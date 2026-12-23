"""Unit tests for PII redaction, structured JSON logs, OTel tracing, and Secret Manager."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from agent.observability.logger import get_logger
from agent.observability.pii_redactor import (
    REDACTED_EMAIL,
    REDACTED_LEAGUE_ID,
    REDACTED_PHONE,
    REDACTED_TOKEN,
    contains_pii,
    redact_data,
    redact_text,
    register_league_id,
)
from agent.observability.tracing import (
    agent_span,
    clear_recorded_spans,
    configure_tracing,
    get_recorded_spans,
    query_span,
    tool_span,
)
from infra.secrets import (
    RuntimeConfig,
    bootstrap_environment,
    get_secret_with_source,
)


def test_pii_redactor_scrubs_secrets_and_preserves_fantasy_ids() -> None:
    # Assemble synthetic key-shaped strings dynamically to avoid secret-scanner false positives.
    legacy_key = "AIza" + "Sy" + "A" * 33
    modern_key = "AQ." + "B" * 50
    jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 8
    hitl_tok = "tok_" + "0123456789abcdef"

    register_league_id("custom_priv_42")
    raw = (
        f"gm@example.com | (555) 234-5678 | +44 20 7946 0958 | "
        f"{legacy_key} | {modern_key} | Bearer {hitl_tok} | {jwt} | "
        f"espn_s2=secretcookie123 | lg_synth_9001 | 123456789012345678 | "
        f"custom_priv_42 | /league/abc999 | p_0102 value 8400"
    )
    scrubbed = redact_text(raw)
    for sensitive in (
        "gm@example.com",
        "234-5678",
        "7946 0958",
        legacy_key,
        modern_key,
        hitl_tok,
        jwt,
        "secretcookie123",
        "lg_synth_9001",
        "123456789012345678",
        "custom_priv_42",
        "abc999",
    ):
        assert sensitive not in scrubbed
    assert REDACTED_EMAIL in scrubbed
    assert REDACTED_PHONE in scrubbed
    assert REDACTED_TOKEN in scrubbed
    assert REDACTED_LEAGUE_ID in scrubbed
    assert "p_0102 value 8400" in scrubbed
    assert contains_pii("Darius Cole (p_0102) is worth 8400.") is False


def test_pii_redactor_handles_nested_and_circular_data() -> None:
    payload: dict = {
        "google_api_key": "not-a-real-key",
        "manager_email": "coach@example.com",
        "phone": "555-111-2222",
        "league_id": "my_league",
        "player_id": "p_0101",
    }
    payload["self"] = payload
    cleaned = redact_data(payload)
    assert cleaned["google_api_key"] == REDACTED_TOKEN
    assert cleaned["manager_email"] == REDACTED_EMAIL
    assert cleaned["phone"] == REDACTED_PHONE
    assert cleaned["league_id"] == REDACTED_LEAGUE_ID
    assert cleaned["player_id"] == "p_0101"
    assert cleaned["self"] == "[CIRCULAR_REF]"


def test_structured_logger_and_otel_trace_correlation() -> None:
    configure_tracing(exporter="memory", force=True)
    clear_recorded_spans()
    buf = io.StringIO()
    log = get_logger("unit_test_obs", level="INFO", stream=buf)

    with query_span("Check roster for gm@example.com", session_id="s1", user_id="u1"):
        with agent_span("scout_agent", model="gemini-3.5-flash-lite"):
            with tool_span("get_league_roster", actor="scout_agent", inputs={"email": "gm@example.com"}):
                with log.operation(
                    "get_league_roster",
                    actor="scout_agent",
                    inputs={"contact": "gm@example.com"},
                    session_id="s1",
                ) as op:
                    op.outputs = {"status": "ok"}

    records = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
    assert [r["event_type"] for r in records] == ["intent", "outcome"]
    assert records[0]["correlation_id"] == records[1]["correlation_id"]
    assert records[0]["trace_id"] == records[1]["trace_id"]
    assert "gm@example.com" not in buf.getvalue()

    spans = get_recorded_spans()
    assert len(spans) == 3
    assert len({s.context.trace_id for s in spans if s.context}) == 1
    assert "gm@example.com" not in json.dumps([dict(s.attributes or {}) for s in spans], default=str)


def test_secret_manager_fetch_cache_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _FakeClient:
        def access_secret_version(self, *, request: dict, timeout: float) -> SimpleNamespace:
            calls.append(request["name"])
            return SimpleNamespace(payload=SimpleNamespace(data=b"  sm-secret-value \n"))

    class _FailingClient:
        def access_secret_version(self, *, request: dict, timeout: float) -> SimpleNamespace:
            raise PermissionError("denied")

    monkeypatch.setenv("GOOGLE_API_KEY", "stale-env-value")
    val1, src1 = get_secret_with_source(
        "GOOGLE_API_KEY",
        project_id="demo-project-123",
        use_secret_manager=True,
        client=_FakeClient(),
    )
    val2, src2 = get_secret_with_source(
        "GOOGLE_API_KEY",
        project_id="demo-project-123",
        use_secret_manager=True,
        client=_FakeClient(),
    )
    assert (val1, src1) == ("sm-secret-value", "secret_manager")
    assert (val2, src2) == ("sm-secret-value", "secret_manager")
    assert len(calls) == 1  # Cached in-process.

    # Failure on a different project cleanly falls back to env var.
    val3, src3 = get_secret_with_source(
        "GOOGLE_API_KEY",
        project_id="other-project-456",
        use_secret_manager=True,
        client=_FailingClient(),
    )
    assert (val3, src3) == ("stale-env-value", "env")

    # Secret value is never exposed in RuntimeConfig repr().
    cfg = RuntimeConfig(google_api_key="super-secret", api_key_source="secret_manager")
    assert "super-secret" not in repr(cfg)


def test_bootstrap_prefers_secret_manager_over_stale_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo-project-123")
    monkeypatch.setenv("GOOGLE_API_KEY", "stale-shell-key")
    monkeypatch.setattr(
        "infra.secrets.load_runtime_config",
        lambda **_: RuntimeConfig(
            google_api_key="fresh-sm-key",
            google_cloud_project="demo-project-123",
            api_key_source="secret_manager",
        ),
    )
    cfg = bootstrap_environment(use_secret_manager=True)
    assert cfg.api_key_source == "secret_manager"
    assert os.environ["GOOGLE_API_KEY"] == "fresh-sm-key"
