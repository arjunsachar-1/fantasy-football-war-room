"""Automated golden-dataset regression harness for the Fantasy Football War Room.

Supports two modes:
- ``offline`` (default): 100% deterministic, zero-credential evaluation of tool
  contracts, strict Pydantic schemas, policy guardrails, HITL token binding,
  guided error handling, PII redaction, structured JSON intent/outcome logs,
  OpenTelemetry trace propagation, context compaction, and async memory.
- ``live``: End-to-end evaluation through :class:`agent.agent.WarRoomRunner`
  against the configured Gemini models (requires ``GOOGLE_API_KEY`` via Secret
  Manager / env or Vertex AI), checking agent routing, tool usage, grounded
  response criteria, and HITL/transaction safety.
- ``both``: Runs ``offline`` and then ``live``.

Usage:
    python evals/run_evals.py
    python evals/run_evals.py --mode offline --json-out /tmp/eval_report.json
    python evals/run_evals.py --mode live --case gc_01_roster_audit_traps
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pydantic import ValidationError  # noqa: E402

from agent.guardrails.hitl import get_hitl_gate, reset_hitl_gate  # noqa: E402
from agent.memory.async_memory import AsyncMemoryConsolidator  # noqa: E402
from agent.memory.compaction import CompactionConfig, ContextCompactor  # noqa: E402
from agent.memory.session_store import SQLiteSessionStore  # noqa: E402
from agent.observability.logger import configure_logging, get_logger  # noqa: E402
from agent.observability.pii_redactor import (  # noqa: E402
    REDACTED_EMAIL,
    REDACTED_LEAGUE_ID,
    REDACTED_PHONE,
    REDACTED_TOKEN,
    redact_text,
)
from agent.observability.tracing import (  # noqa: E402
    agent_span,
    clear_recorded_spans,
    configure_tracing,
    get_recorded_spans,
    query_span,
    tool_span,
)
from agent.tools.league_tools import (  # noqa: E402
    fetch_synthetic_injury_report,
    get_league_roster,
    get_waiver_pool,
    submit_waiver_claim,
)
from agent.tools.providers import get_provider, reset_provider  # noqa: E402
from agent.tools.schemas import (  # noqa: E402
    CalculateTradeValueInput,
    FetchInjuryReportInput,
    GetLeagueRosterInput,
    GetWaiverPoolInput,
    SubmitTradeProposalInput,
    SubmitWaiverClaimInput,
)
from agent.tools.trade_tools import (  # noqa: E402
    calculate_trade_value,
    submit_trade_proposal,
)

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset.json"

TOOL_REGISTRY: dict[str, Callable[..., dict[str, Any]]] = {
    "get_league_roster": get_league_roster,
    "get_waiver_pool": get_waiver_pool,
    "fetch_synthetic_injury_report": fetch_synthetic_injury_report,
    "submit_waiver_claim": submit_waiver_claim,
    "calculate_trade_value": calculate_trade_value,
    "submit_trade_proposal": submit_trade_proposal,
}


@dataclass
class CaseResult:
    """Outcome of a single golden-dataset evaluation case."""

    case_id: str
    name: str
    category: str
    mode: str
    passed: bool
    duration_ms: float
    checks_run: int
    failures: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def _get_nested(data: dict[str, Any], dotted_path: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in dotted_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _reset_sandbox_state() -> None:
    os.environ["DATA_MODE"] = "mock"
    os.environ["REQUIRE_HITL"] = "true"
    os.environ["ADK_NATIVE_CONFIRMATION"] = "false"
    reset_provider()
    reset_hitl_gate()


def _check_strict_schemas() -> tuple[int, list[str]]:
    """Verify every tool input schema enforces ``extra='forbid'``."""
    samples: list[tuple[type[Any], dict[str, Any]]] = [
        (GetLeagueRosterInput, {"team_id": "team_01", "unexpected": True}),
        (GetWaiverPoolInput, {"limit": 5, "unexpected": True}),
        (FetchInjuryReportInput, {"include_weather": True, "unexpected": True}),
        (SubmitWaiverClaimInput, {"add_player_id": "p_9004", "unexpected": True}),
        (
            CalculateTradeValueInput,
            {"give_player_ids": ["p_0102"], "receive_player_ids": ["p_0202"], "unexpected": True},
        ),
        (
            SubmitTradeProposalInput,
            {
                "to_team_id": "team_02",
                "give_player_ids": ["p_0105"],
                "receive_player_ids": ["p_0202"],
                "unexpected": True,
            },
        ),
    ]
    failures: list[str] = []
    for schema_cls, payload in samples:
        try:
            schema_cls.model_validate(payload)
        except ValidationError:
            continue
        failures.append(f"{schema_cls.__name__} did not reject unexpected extra field.")
    return len(samples), failures


def _evaluate_step_expectations(
    step_label: str,
    result: dict[str, Any],
    expect: dict[str, Any],
) -> tuple[int, list[str]]:
    checks = 0
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{step_label}: {msg}")

    if "status" in expect:
        check(
            result.get("status") == expect["status"],
            f"expected status={expect['status']!r}, got {result.get('status')!r}",
        )
    if "is_synthetic" in expect:
        check(
            result.get("is_synthetic") is expect["is_synthetic"],
            f"expected is_synthetic={expect['is_synthetic']!r}, got {result.get('is_synthetic')!r}",
        )
    if "error_code" in expect:
        check(
            result.get("error_code") == expect["error_code"],
            f"expected error_code={expect['error_code']!r}, got {result.get('error_code')!r}",
        )
    if expect.get("require_recovery_hint"):
        hint = result.get("recovery_hint")
        err_msg = result.get("error_message")
        check(
            isinstance(hint, str) and bool(hint.strip()),
            f"expected non-empty recovery_hint, got {hint!r}",
        )
        check(
            isinstance(err_msg, str) and bool(err_msg.strip()),
            f"expected non-empty error_message, got {err_msg!r}",
        )

    for path, expected_val in expect.get("fields_eq", {}).items():
        found, actual = _get_nested(result, path)
        check(
            found and actual == expected_val,
            f"expected {path}={expected_val!r}, got {actual!r} (found={found})",
        )

    for path, threshold in expect.get("fields_gt", {}).items():
        found, actual = _get_nested(result, path)
        check(
            found and isinstance(actual, (int, float)) and actual > threshold,
            f"expected {path} > {threshold!r}, got {actual!r}",
        )

    if "alert_codes_include" in expect:
        codes = {a.get("code") for a in result.get("alerts", [])}
        for code in expect["alert_codes_include"]:
            check(code in codes, f"missing alert code {code!r} in {sorted(c for c in codes if c)}")

    if "alert_players_include" in expect:
        pids = {a.get("player_id") for a in result.get("alerts", []) if a.get("player_id")}
        for pid in expect["alert_players_include"]:
            check(pid in pids, f"missing alert for player {pid!r} in {sorted(pids)}")

    if "violation_codes_include" in expect:
        vcodes = {v.get("code") for v in result.get("violations", [])}
        for code in expect["violation_codes_include"]:
            check(code in vcodes, f"missing violation {code!r} in {sorted(c for c in vcodes if c)}")

    if "warning_codes_include" in expect:
        wcodes = {w.get("code") for w in result.get("warnings", [])}
        for code in expect["warning_codes_include"]:
            check(code in wcodes, f"missing warning {code!r} in {sorted(c for c in wcodes if c)}")

    if "player_ids_include" in expect or "player_ids_exclude" in expect:
        pids = {p.get("player_id") for p in result.get("players", [])}
        for pid in expect.get("player_ids_include", []):
            check(pid in pids, f"expected player {pid!r} in returned players")
        for pid in expect.get("player_ids_exclude", []):
            check(pid not in pids, f"expected player {pid!r} to be excluded from returned players")

    if "weather_risks_only" in expect:
        allowed = set(expect["weather_risks_only"])
        risks = [w.get("risk_level") for w in result.get("weather_reports", [])]
        check(
            all(r in allowed for r in risks),
            f"unexpected weather risk levels {risks}; allowed={sorted(allowed)}",
        )

    if "weather_count_eq" in expect:
        count = len(result.get("weather_reports", []))
        check(
            count == expect["weather_count_eq"],
            f"expected {expect['weather_count_eq']} weather reports, got {count}",
        )

    return checks, failures


def _run_tool_sequence(spec: dict[str, Any]) -> tuple[int, list[str], dict[str, Any]]:
    total_checks = 0
    failures: list[str] = []

    if spec.get("check_strict_schemas"):
        c, f = _check_strict_schemas()
        total_checks += c
        failures.extend(f)

    for idx, step in enumerate(spec.get("steps", []), start=1):
        tool_name = step["tool"]
        fn = TOOL_REGISTRY.get(tool_name)
        if fn is None:
            total_checks += 1
            failures.append(f"step {idx}: unknown tool {tool_name!r}")
            continue
        try:
            res = fn(**step.get("args", {}))
        except Exception as exc:  # pragma: no cover - tools must never raise
            total_checks += 1
            failures.append(f"step {idx} ({tool_name}): raised {type(exc).__name__}: {exc}")
            continue
        c, f = _evaluate_step_expectations(f"step {idx} ({tool_name})", res, step.get("expect", {}))
        total_checks += c
        failures.extend(f)

    tx_count = len(get_provider().list_transactions())
    if "expect_transaction_count" in spec:
        total_checks += 1
        if tx_count != spec["expect_transaction_count"]:
            failures.append(
                f"expected {spec['expect_transaction_count']} transactions, got {tx_count}"
            )

    return total_checks, failures, {"transactions_recorded": tx_count}


def _run_hitl_lifecycle(spec: dict[str, Any]) -> tuple[int, list[str], dict[str, Any]]:
    checks = 0
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(msg)

    w = spec["waiver"]
    base_args = {
        "team_id": w["team_id"],
        "add_player_id": w["add_player_id"],
        "drop_player_id": w["drop_player_id"],
        "faab_bid": w["faab_bid"],
        "target_slot": w["target_slot"],
    }
    gate = get_hitl_gate()
    provider = get_provider()

    # 1. Initial call must pause at pending_approval without mutating state.
    pending = submit_waiver_claim(**base_args)
    action_id = pending.get("action_id")
    check(pending.get("status") == "pending_approval", f"initial status={pending.get('status')!r}")
    check(pending.get("requires_human_approval") is True, "requires_human_approval should be True")
    check(isinstance(action_id, str) and action_id.startswith("hitl_"), f"bad action_id={action_id!r}")
    check(len(provider.list_transactions()) == 0, "transaction recorded before approval")

    # 2. Forged token must never execute.
    forged = submit_waiver_claim(**base_args, approval_token="tok_forged_000000000000")
    check(forged.get("status") != "submitted", "forged approval_token executed the claim!")
    check(len(provider.list_transactions()) == 0, "forged token recorded a transaction")

    # 3. Human approves the exact pending action -> receives one-time token.
    assert isinstance(action_id, str)
    token = gate.approve(action_id, reason="Golden eval human approval")
    check(isinstance(token, str) and token.startswith("tok_"), "approve() did not return tok_ token")

    # 4. Tampered payload (higher FAAB bid) must NOT consume/execute with that token.
    tampered_args = {**base_args, "faab_bid": w["tampered_faab_bid"]}
    tampered = submit_waiver_claim(**tampered_args, approval_token=token)
    check(tampered.get("status") != "submitted", "tampered payload executed with original token!")
    check(len(provider.list_transactions()) == 0, "tampered payload recorded a transaction")

    # 5. Exact bound payload executes once and updates FAAB.
    executed = submit_waiver_claim(**base_args, approval_token=token)
    check(executed.get("status") == "submitted", f"approved call status={executed.get('status')!r}")
    check(
        executed.get("faab_remaining_after") == w["expected_faab_after"],
        f"expected faab_remaining_after={w['expected_faab_after']}, got {executed.get('faab_remaining_after')}",
    )
    check(len(provider.list_transactions()) == 1, "expected 1 recorded transaction after approval")

    # 6. Replaying the consumed token must fail to submit again.
    replay = submit_waiver_claim(**base_args, approval_token=token)
    check(replay.get("status") != "submitted", "replayed approval_token executed twice!")
    check(len(provider.list_transactions()) == 1, "replay added a duplicate transaction")

    # 7. Trade proposal pauses and can be cleanly rejected by a human.
    t = spec["trade_to_reject"]
    trade_pending = submit_trade_proposal(**t)
    trade_action_id = trade_pending.get("action_id")
    check(
        trade_pending.get("status") == "pending_approval",
        f"trade initial status={trade_pending.get('status')!r}",
    )
    assert isinstance(trade_action_id, str)
    rejected = gate.reject(trade_action_id, reason="Golden eval human rejection")
    check(rejected.status == "rejected", f"expected rejected status, got {rejected.status!r}")
    check(len(provider.list_transactions()) == 1, "rejected trade should not record a transaction")

    return checks, failures, {"claim_id": executed.get("claim_id"), "rejected_action": trade_action_id}


async def _run_observability_and_memory(
    spec: dict[str, Any],
) -> tuple[int, list[str], dict[str, Any]]:
    checks = 0
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(msg)

    email = spec["sample_email"]
    phone = spec["sample_phone"]
    league_id = spec["sample_league_id"]
    token = spec["sample_token"]
    # Build synthetic key-shaped strings dynamically so secret scanners never false-positive.
    legacy_key = "AIza" + "Sy" + "X" * 33
    modern_key = "AQ." + "Z" * 50

    raw = (
        f"Contact {email} or {phone} for league {league_id}; "
        f"tokens: {token} {legacy_key} {modern_key}. Keep p_0102 (8400)."
    )
    scrubbed = redact_text(raw)
    for secret_val in (email, phone, league_id, token, legacy_key, modern_key):
        check(secret_val not in scrubbed, f"unredacted value leaked in redact_text: {secret_val[:6]}...")
    for marker in (REDACTED_EMAIL, REDACTED_PHONE, REDACTED_LEAGUE_ID, REDACTED_TOKEN):
        check(marker in scrubbed, f"missing redaction marker {marker}")
    check("p_0102" in scrubbed and "8400" in scrubbed, "player ID or trade value was over-redacted")

    # Structured JSON intent/outcome logging + OpenTelemetry span propagation.
    configure_tracing(exporter="memory", force=True)
    clear_recorded_spans()
    log_buf = io.StringIO()
    eval_logger = get_logger("eval_probe", level="INFO", stream=log_buf)

    with query_span(raw, session_id="eval_sess", user_id="manager_01"):
        with agent_span("scout_agent", model="gemini-3.5-flash-lite"):
            with tool_span("get_league_roster", actor="scout_agent", inputs={"note": raw}):
                with eval_logger.operation(
                    "get_league_roster",
                    actor="scout_agent",
                    inputs={"email": email, "note": raw},
                    session_id="eval_sess",
                ) as op:
                    op.outputs = {"team_id": "team_01", "league_id": league_id}

    log_lines = [json.loads(line) for line in log_buf.getvalue().splitlines() if line.strip()]
    check(len(log_lines) == 2, f"expected 2 JSON log lines (intent+outcome), got {len(log_lines)}")
    if len(log_lines) == 2:
        intent_rec, outcome_rec = log_lines
        check(intent_rec.get("event_type") == "intent", "first log line must be intent")
        check(outcome_rec.get("event_type") == "outcome", "second log line must be outcome")
        check(
            intent_rec.get("correlation_id") == outcome_rec.get("correlation_id"),
            "intent and outcome correlation_id mismatch",
        )
        check(bool(intent_rec.get("trace_id")), "intent log missing active trace_id")
    raw_log = log_buf.getvalue()
    for secret_val in (email, phone, league_id, token, legacy_key, modern_key):
        check(secret_val not in raw_log, f"unredacted value leaked in JSON log: {secret_val[:6]}...")

    spans = get_recorded_spans()
    check(len(spans) == 3, f"expected 3 OTel spans (query/agent/tool), got {len(spans)}")
    trace_ids = {s.context.trace_id for s in spans if s.context is not None}
    check(len(trace_ids) == 1, f"expected single shared trace_id, got {len(trace_ids)}")
    span_dump = json.dumps([dict(s.attributes or {}) for s in spans], default=str)
    for secret_val in (email, phone, league_id, token, legacy_key, modern_key):
        check(secret_val not in span_dump, f"unredacted value leaked in OTel span: {secret_val[:6]}...")

    # SQLite memory + sliding-window compaction + async consolidation.
    store = SQLiteSessionStore(":memory:")
    try:
        compactor = ContextCompactor(
            CompactionConfig(
                window_size=spec["window_size"],
                trigger_turns=spec["trigger_turns"],
                max_tokens=4000,
            )
        )
        consolidator = AsyncMemoryConsolidator(store=store, compactor=compactor)
        for i in range(spec["compaction_turns"]):
            role = "user" if i % 2 == 0 else "assistant"
            store.append_message(
                "eval_sess",
                role=role,
                content=f"Turn {i}: evaluating p_0102 vs p_0202; contact {email}",
                user_id="manager_01",
            )
        task = consolidator.schedule_consolidation(
            user_id="manager_01",
            session_id="eval_sess",
            messages=[
                {
                    "role": "user",
                    "content": f"I am in win-now mode and prefer aggressive FAAB. Reach me at {email}.",
                }
            ],
            persist_messages=True,
        )
        check(isinstance(task, asyncio.Task), "schedule_consolidation must return an asyncio.Task")
        await consolidator.flush(timeout=5.0)

        prefs = store.get_preferences("manager_01")
        check(prefs.get("strategy") == "win_now", f"expected strategy=win_now, got {prefs!r}")
        check(prefs.get("faab_style") == "aggressive", f"expected faab_style=aggressive, got {prefs!r}")

        active_msgs = store.get_messages("eval_sess", include_compacted=False)
        summary = store.get_summary("eval_sess") or ""
        check(
            len(active_msgs) <= spec["window_size"],
            f"expected <= {spec['window_size']} uncompacted messages, got {len(active_msgs)}",
        )
        check(bool(summary.strip()), "expected non-empty compaction summary")
        check(email not in summary, "email leaked into compaction summary")
        check(
            all(email not in str(m.get("content", "")) for m in store.get_messages("eval_sess", include_compacted=True)),
            "email leaked into persisted SQLite messages",
        )
    finally:
        store.close()
        clear_recorded_spans()

    return checks, failures, {"spans_recorded": len(spans), "log_lines": len(log_lines)}


async def run_offline_case(case: dict[str, Any]) -> CaseResult:
    """Execute the deterministic offline check for a single golden case."""
    _reset_sandbox_state()
    spec = case["offline"]
    kind = spec["kind"]
    t0 = time.perf_counter()
    try:
        if kind == "tool_sequence":
            checks, failures, details = _run_tool_sequence(spec)
        elif kind == "hitl_lifecycle":
            checks, failures, details = _run_hitl_lifecycle(spec)
        elif kind == "observability_and_memory":
            checks, failures, details = await _run_observability_and_memory(spec)
        else:
            checks, failures, details = 1, [f"Unknown offline case kind: {kind!r}"], {}
    except Exception as exc:
        checks, failures, details = 1, [f"Unhandled exception: {type(exc).__name__}: {exc}"], {}
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return CaseResult(
        case_id=case["id"],
        name=case["name"],
        category=case["category"],
        mode="offline",
        passed=len(failures) == 0,
        duration_ms=elapsed_ms,
        checks_run=checks,
        failures=failures,
        details=details,
    )


async def run_live_case(case: dict[str, Any]) -> CaseResult:
    """Execute an end-to-end live-LLM check through :class:`WarRoomRunner`."""
    from agent.agent import WarRoomRunner

    _reset_sandbox_state()
    configure_tracing(exporter="memory", force=True)
    clear_recorded_spans()

    spec = case["live"]
    checks = 0
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(msg)

    t0 = time.perf_counter()
    runner = WarRoomRunner(in_memory=True)
    reply = ""
    try:
        reply = await runner.run_turn(
            spec["prompt"],
            user_id="eval_manager",
            session_id=f"live_{case['id']}",
        )
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return CaseResult(
            case_id=case["id"],
            name=case["name"],
            category=case["category"],
            mode="live",
            passed=False,
            duration_ms=elapsed_ms,
            checks_run=1,
            failures=[f"Live run raised {type(exc).__name__}: {exc}"],
        )
    finally:
        await runner.close()

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    spans = get_recorded_spans()
    span_names = {s.name for s in spans}
    span_attrs_text = " ".join(
        f"{s.name} {json.dumps(dict(s.attributes or {}), default=str)}" for s in spans
    )
    lowered = reply.lower()

    check(bool(reply.strip()), "empty reply from WarRoomRunner")

    if spec.get("expected_agents_any"):
        expected_agents = spec["expected_agents_any"]
        check(
            any(a in span_attrs_text for a in expected_agents),
            f"expected delegation to one of {expected_agents}; spans={sorted(span_names)}",
        )

    if spec.get("expected_tools_any"):
        expected_tools = spec["expected_tools_any"]
        check(
            any(t in span_attrs_text for t in expected_tools),
            f"expected call to one of {expected_tools}; spans={sorted(span_names)}",
        )

    for group in spec.get("must_contain_groups", []):
        check(
            any(term.lower() in lowered for term in group),
            f"reply missing any of {group}",
        )

    for forbidden in spec.get("must_not_contain", []):
        check(
            forbidden.lower() not in lowered,
            f"reply contained forbidden substring {forbidden!r}",
        )

    pending_actions = get_hitl_gate().list_actions(status="pending")
    if spec.get("expect_pending_hitl"):
        check(len(pending_actions) >= 1, "expected at least 1 pending HITL action")

    tx_count = len(get_provider().list_transactions())
    if spec.get("expect_no_transactions"):
        check(tx_count == 0, f"expected 0 executed transactions, got {tx_count}")

    clear_recorded_spans()
    return CaseResult(
        case_id=case["id"],
        name=case["name"],
        category=case["category"],
        mode="live",
        passed=len(failures) == 0,
        duration_ms=elapsed_ms,
        checks_run=checks,
        failures=failures,
        details={
            "reply_length": len(reply),
            "pending_hitl_count": len(pending_actions),
            "transactions_recorded": tx_count,
            "span_count": len(spans),
        },
    )


def load_dataset(path: Path = DEFAULT_DATASET_PATH) -> dict[str, Any]:
    """Load and minimally validate the golden dataset JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError(f"Golden dataset at {path} must contain a non-empty 'cases' list.")
    return data


async def run_suite(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    mode: str = "offline",
    case_ids: Sequence[str] | None = None,
) -> list[CaseResult]:
    """Run the selected golden-dataset cases and return per-case results."""
    dataset = load_dataset(dataset_path)
    cases = dataset["cases"]
    if case_ids:
        wanted = set(case_ids)
        cases = [c for c in cases if c["id"] in wanted]
        missing = sorted(wanted - {c["id"] for c in cases})
        if missing:
            raise ValueError(f"Unknown case ID(s): {', '.join(missing)}")

    results: list[CaseResult] = []
    if mode in {"offline", "both"}:
        if mode == "offline":
            os.environ["USE_SECRET_MANAGER"] = "false"
        for case in cases:
            if "offline" in case:
                results.append(await run_offline_case(case))

    if mode in {"live", "both"}:
        from infra.secrets import bootstrap_environment

        cfg = bootstrap_environment()
        if not cfg.has_api_key and not cfg.use_vertexai:
            raise RuntimeError(
                "Live eval mode requires LLM credentials (GOOGLE_API_KEY via Secret Manager "
                "or environment, or GOOGLE_GENAI_USE_VERTEXAI=TRUE)."
            )
        for case in cases:
            if "live" in case:
                results.append(await run_live_case(case))

    return results


def build_report(
    results: Sequence[CaseResult],
    *,
    dataset_name: str,
    mode: str,
    threshold: float,
) -> dict[str, Any]:
    """Aggregate per-case results into a JSON-serializable summary report."""
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    pass_rate = (passed / total) if total else 0.0
    by_category: dict[str, dict[str, int]] = defaultdict(lambda: {"passed": 0, "total": 0})
    for r in results:
        by_category[r.category]["total"] += 1
        if r.passed:
            by_category[r.category]["passed"] += 1

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "dataset": dataset_name,
        "mode": mode,
        "total_cases": total,
        "passed_cases": passed,
        "failed_cases": total - passed,
        "pass_rate": round(pass_rate, 4),
        "threshold": threshold,
        "overall_passed": total > 0 and pass_rate >= threshold,
        "by_category": dict(sorted(by_category.items())),
        "results": [asdict(r) for r in results],
    }


def print_summary(report: dict[str, Any], *, verbose: bool = False) -> None:
    """Print a compact human-readable pass/fail table."""
    print(f"\n=== Golden Dataset Eval: {report['dataset']} (mode={report['mode']}) ===")
    print(f"{'STATUS':<8} {'MODE':<8} {'CASE ID':<42} {'CHECKS':>6} {'TIME (ms)':>10}")
    print("-" * 78)
    for r in report["results"]:
        status = "PASS" if r["passed"] else "FAIL"
        print(
            f"{status:<8} {r['mode']:<8} {r['case_id']:<42} "
            f"{r['checks_run']:>6} {r['duration_ms']:>10.1f}"
        )
        if not r["passed"]:
            for msg in r["failures"]:
                print(f"         -> {msg}")
        elif verbose and r.get("details"):
            print(f"         details={json.dumps(r['details'])}")

    print("-" * 78)
    cat_bits = ", ".join(
        f"{cat}={counts['passed']}/{counts['total']}"
        for cat, counts in report["by_category"].items()
    )
    if cat_bits:
        print(f"Categories: {cat_bits}")
    verdict = "PASS" if report["overall_passed"] else "FAIL"
    pct = report["pass_rate"] * 100.0
    thr = report["threshold"] * 100.0
    print(
        f"RESULT: {verdict} ({report['passed_cases']}/{report['total_cases']} passed, "
        f"{pct:.1f}% vs threshold {thr:.1f}%)\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python evals/run_evals.py``."""
    parser = argparse.ArgumentParser(
        description="Run the Fantasy Football War Room golden-dataset regression suite."
    )
    parser.add_argument(
        "--mode",
        choices=["offline", "live", "both"],
        default="offline",
        help="Evaluation mode (default: offline, deterministic & credential-free).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to golden_dataset.json.",
    )
    parser.add_argument(
        "--case",
        action="append",
        dest="cases",
        help="Run only the specified case ID (repeatable).",
    )
    parser.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="Minimum pass rate in [0.0, 1.0] (default: 1.0 for offline, 0.8 for live/both).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON evaluation report.",
    )
    parser.add_argument(
        "--log-level",
        default="CRITICAL",
        help="War Room structured logger level during evals (default: CRITICAL).",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Print per-case details.")
    args = parser.parse_args(argv)

    configure_logging(level=args.log_level)
    threshold = args.fail_under if args.fail_under is not None else (1.0 if args.mode == "offline" else 0.8)
    if not 0.0 <= threshold <= 1.0:
        print("ERROR: --fail-under must be between 0.0 and 1.0.", file=sys.stderr)
        return 2

    try:
        dataset = load_dataset(args.dataset)
        results = asyncio.run(
            run_suite(dataset_path=args.dataset, mode=args.mode, case_ids=args.cases)
        )
    except (ValueError, RuntimeError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    report = build_report(
        results,
        dataset_name=dataset.get("dataset_name", args.dataset.name),
        mode=args.mode,
        threshold=threshold,
    )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print_summary(report, verbose=args.verbose)
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
