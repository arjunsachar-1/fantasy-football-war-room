"""Unit tests for roster-legality guardrails, HITL approval gate, and runner commands."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent.agent import WarRoomRunner
from agent.guardrails.hitl import HITLGate, check_tool_hitl, get_hitl_gate
from agent.guardrails.policy_plugin import self_evaluate_response
from agent.tools.league_tools import submit_waiver_claim
from agent.tools.providers import get_provider
from agent.tools.trade_tools import submit_trade_proposal


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        (
            {"add_player_id": "p_9001", "drop_player_id": "p_0110", "target_slot": "ACTIVE"},
            "CANNOT_START_IR_PLAYER",
        ),
        ({"add_player_id": "p_9001", "target_slot": "IR"}, "IR_SLOT_FULL"),
        ({"add_player_id": "p_9007", "target_slot": "IR"}, "ILLEGAL_IR_PLACEMENT"),
        ({"add_player_id": "p_9004", "drop_player_id": "p_0102", "faab_bid": 10}, "UNDROPPABLE_PLAYER"),
        ({"add_player_id": "p_9004", "drop_player_id": "p_0108", "faab_bid": 10}, "MIN_POSITION_VIOLATION"),
        (
            {"add_player_id": "p_9004", "drop_player_id": "p_0115", "target_slot": "BN"},
            "IR_DROP_DOES_NOT_FREE_ACTIVE_SLOT",
        ),
        ({"add_player_id": "p_9004", "drop_player_id": "p_0110", "faab_bid": 99}, "INSUFFICIENT_FAAB"),
        ({"add_player_id": "p_9004", "faab_bid": 10}, "ROSTER_FULL_DROP_REQUIRED"),
        ({"add_player_id": "p_9999", "drop_player_id": "p_0110"}, "PLAYER_NOT_FOUND"),
    ],
)
def test_waiver_policy_blocks(kwargs: dict, expected_code: str) -> None:
    res = submit_waiver_claim(**kwargs)
    assert res["status"] == "blocked_by_policy"
    assert res["error_code"] == expected_code
    assert res["recovery_hint"]
    assert get_provider().list_transactions() == []


def test_lopsided_trade_block_and_explicit_override() -> None:
    blocked = submit_trade_proposal("team_02", ["p_0102"], ["p_0202"])
    assert blocked["status"] == "blocked_by_policy"
    assert blocked["error_code"] == "EXTREMELY_LOPSIDED_TRADE"

    # Explicit acknowledgment still stops at the mandatory HITL gate.
    overridden = submit_trade_proposal(
        "team_02", ["p_0102"], ["p_0202"], acknowledge_lopsided=True
    )
    assert overridden["status"] == "pending_approval"
    assert overridden["requires_human_approval"] is True
    assert get_provider().list_transactions() == []


def test_hitl_gate_payload_binding_single_use_and_expiry() -> None:
    gate = HITLGate(ttl_seconds=60)
    payload = {"team_id": "team_01", "add_player_id": "p_9004", "faab_bid": 18}

    first = gate.evaluate_and_consume("waiver_claim", payload=payload, summary="Add p_9004")
    assert first.status == "pending_approval"
    assert first.action_id is not None

    # Forged token cannot approve.
    forged = gate.evaluate_and_consume(
        "waiver_claim",
        payload=payload,
        summary="Add p_9004",
        approval_token="tok_not_a_real_token_1234",
    )
    assert forged.status != "approved"

    token = gate.approve(first.action_id)
    stored = gate.get_action(first.action_id)
    assert stored is not None
    assert stored.approval_token_hash is not None
    assert token not in stored.approval_token_hash  # Only SHA-256 digest is stored.

    # Tampered payload cannot reuse the token.
    tampered = gate.evaluate_and_consume(
        "waiver_claim",
        payload={**payload, "faab_bid": 50},
        summary="Add p_9004",
        approval_token=token,
    )
    assert tampered.status != "approved"

    # Exact payload consumes the token once.
    approved = gate.evaluate_and_consume(
        "waiver_claim", payload=payload, summary="Add p_9004", approval_token=token
    )
    assert approved.status == "approved"

    # Replay is denied.
    replay = gate.evaluate_and_consume(
        "waiver_claim", payload=payload, summary="Add p_9004", approval_token=token
    )
    assert replay.status != "approved"

    # Expired pending action cannot be approved (request_approval returns a deep copy).
    expiring = gate.request_approval(
        "waiver_claim", payload={**payload, "faab_bid": 5}, summary="Expiring claim"
    )
    gate._actions[expiring.action_id].expires_at = (
        datetime.now(UTC) - timedelta(seconds=10)
    ).isoformat()
    with pytest.raises(ValueError, match="expired"):
        gate.approve(expiring.action_id)


def test_hitl_adk_native_confirmation_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADK_NATIVE_CONFIRMATION", "true")
    gate = HITLGate(ttl_seconds=60)
    requested: list[dict] = []

    def _req_confirm(*, hint: str, payload: dict) -> None:
        requested.append({"hint": hint, "payload": payload})

    ctx_pending = SimpleNamespace(
        session=SimpleNamespace(id="s1", user_id="u1"),
        tool_confirmation=None,
        request_confirmation=_req_confirm,
    )
    d1 = check_tool_hitl(
        "waiver_claim",
        payload={"add_player_id": "p_9004"},
        summary="Add p_9004",
        tool_context=ctx_pending,  # type: ignore[arg-type]
        gate=gate,
    )
    assert d1.status == "pending_approval"
    assert len(requested) == 1

    ctx_yes = SimpleNamespace(
        session=SimpleNamespace(id="s1", user_id="u1"),
        tool_confirmation=SimpleNamespace(confirmed=True),
    )
    d2 = check_tool_hitl(
        "waiver_claim",
        payload={"add_player_id": "p_9004"},
        summary="Add p_9004",
        tool_context=ctx_yes,  # type: ignore[arg-type]
        gate=gate,
    )
    assert d2.status == "approved"

    ctx_no = SimpleNamespace(
        session=SimpleNamespace(id="s1", user_id="u1"),
        tool_confirmation=SimpleNamespace(confirmed=False),
    )
    d3 = check_tool_hitl(
        "waiver_claim",
        payload={"add_player_id": "p_9004"},
        summary="Add p_9004",
        tool_context=ctx_no,  # type: ignore[arg-type]
        gate=gate,
    )
    assert d3.status == "rejected"


def test_self_evaluate_response_flags_unavailable_starter() -> None:
    issues = self_evaluate_response(
        "You should start Marcus Vance (p_9001) this week!",
        executed_actions=[],
        provider=get_provider(),
    )
    assert any(i.code == "UNAVAILABLE_STARTER_MENTION" for i in issues)


async def test_runner_human_control_commands_work_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "FALSE")

    runner = WarRoomRunner(in_memory=True)
    try:
        assert "No pending" in await runner.run_turn("pending")

        w = submit_waiver_claim("p_9004", "p_0110", faab_bid=18, target_slot="ACTIVE")
        action_id = w["action_id"]
        assert action_id in await runner.run_turn("pending")

        approved_msg = await runner.run_turn(f"approve {action_id} looks great")
        assert "Approved and submitted" in approved_msg
        assert "$44" in approved_msg

        t = submit_trade_proposal("team_02", ["p_0105"], ["p_0202"])
        rejected_msg = await runner.run_turn(f"reject {t['action_id']} holding Foster")
        assert "Cancelled" in rejected_msg
        assert get_hitl_gate().get_action(t["action_id"]).status == "rejected"  # type: ignore[union-attr]

        prefs_msg = await runner.run_turn("prefs")
        assert action_id in prefs_msg

        missing_creds = await runner.run_turn("Check my roster.")
        assert "GOOGLE_API_KEY is not configured" in missing_creds
    finally:
        await runner.close()
