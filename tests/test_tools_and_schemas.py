"""Unit tests for strict Pydantic schemas, data providers, and War Room tools."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent.guardrails.hitl import get_hitl_gate
from agent.tools.league_tools import (
    fetch_synthetic_injury_report,
    get_league_roster,
    get_waiver_pool,
    submit_waiver_claim,
)
from agent.tools.providers import (
    MockProvider,
    ReadOnlyProviderError,
    SleeperProvider,
    get_provider,
)
from agent.tools.schemas import (
    CalculateTradeValueInput,
    FetchInjuryReportInput,
    GetLeagueRosterInput,
    GetWaiverPoolInput,
    Player,
    SubmitTradeProposalInput,
    SubmitWaiverClaimInput,
)
from agent.tools.trade_tools import calculate_trade_value

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@pytest.mark.parametrize(
    ("schema_cls", "payload"),
    [
        (GetLeagueRosterInput, {"team_id": "team_01", "extra_field": 1}),
        (GetWaiverPoolInput, {"limit": 5, "extra_field": 1}),
        (FetchInjuryReportInput, {"include_weather": True, "extra_field": 1}),
        (SubmitWaiverClaimInput, {"add_player_id": "p_9004", "extra_field": 1}),
        (
            CalculateTradeValueInput,
            {"give_player_ids": ["p_0102"], "receive_player_ids": ["p_0202"], "extra_field": 1},
        ),
        (
            SubmitTradeProposalInput,
            {
                "to_team_id": "team_02",
                "give_player_ids": ["p_0105"],
                "receive_player_ids": ["p_0202"],
                "extra_field": 1,
            },
        ),
        (
            Player,
            {
                "player_id": "p_0001",
                "name": "Test Player",
                "position": "RB",
                "nfl_team": "MET",
                "extra_field": 1,
            },
        ),
    ],
)
def test_strict_schemas_forbid_extra_fields(schema_cls: type, payload: dict) -> None:
    with pytest.raises(ValidationError):
        schema_cls.model_validate(payload)


def test_get_league_roster_default_and_all_teams() -> None:
    res = get_league_roster(include_all_teams=True, include_waiver_pool=True, max_waiver_results=5)
    assert res["status"] == "ok"
    assert res["is_synthetic"] is True
    assert res["team"]["team_id"] == "team_01"
    assert res["active_roster_count"] == 14
    assert res["ir_roster_count"] == 1
    assert len(res["all_teams_summary"]) == 10
    assert len(res["waiver_pool"]) == 5
    alert_codes = {a["code"] for a in res["alerts"]}
    assert {"STARTER_OUT", "STARTER_ON_BYE", "PLAYER_QUESTIONABLE"} <= alert_codes


def test_get_league_roster_invalid_team_and_position_return_guided_errors() -> None:
    missing = get_league_roster(team_id="team_99")
    assert missing["status"] == "error"
    assert missing["error_code"] == "TEAM_NOT_FOUND"
    assert missing["recovery_hint"]

    bad_pos = get_league_roster(position_filter="PUNTER")
    assert bad_pos["status"] == "error"
    assert bad_pos["error_code"] == "INVALID_INPUT"
    assert bad_pos["recovery_hint"]


def test_get_waiver_pool_filters_and_sorting() -> None:
    res = get_waiver_pool(
        position="RB",
        exclude_bye_week=True,
        exclude_ir_and_out=True,
        sort_by="projected_points_week",
        limit=10,
    )
    assert res["status"] == "ok"
    ids = [p["player_id"] for p in res["players"]]
    assert "p_9004" in ids
    assert "p_9006" not in ids  # PUP
    assert "p_9007" not in ids  # OUT
    assert "p_9010" not in ids  # Week 9 bye
    projs = [p["projected_points_week"] for p in res["players"]]
    assert projs == sorted(projs, reverse=True)


def test_fetch_injury_report_weather_and_unknown_player() -> None:
    res = fetch_synthetic_injury_report(
        player_ids=["p_0104", "p_0102"],
        include_weather=True,
        min_weather_risk="SEVERE",
    )
    assert res["status"] == "ok"
    assert [i["player_id"] for i in res["injuries"]] == ["p_0104"]
    assert res["injuries"][0]["ir_eligible"] is False
    assert "p_0102" in res["healthy_checked_player_ids"]
    assert len(res["weather_reports"]) == 1
    assert res["weather_reports"][0]["risk_level"] == "SEVERE"

    err = fetch_synthetic_injury_report(player_ids=["p_does_not_exist"])
    assert err["status"] == "error"
    assert err["error_code"] == "PLAYER_NOT_FOUND"
    assert err["recovery_hint"]


def test_calculate_trade_value_formats_and_consolidation() -> None:
    one_qb = calculate_trade_value(["p_0101"], ["p_0201"], trade_format="1qb_ppr")
    two_qb = calculate_trade_value(["p_0101"], ["p_0201"], trade_format="2qb_ppr")
    assert one_qb["status"] == "ok" and two_qb["status"] == "ok"
    assert two_qb["give"]["raw_value"] > one_qb["give"]["raw_value"]

    two_for_one = calculate_trade_value(
        ["p_0102"], ["p_0202", "p_0204"], team_id="team_01", partner_team_id="team_02"
    )
    assert two_for_one["status"] == "ok"
    assert two_for_one["give"]["roster_spot_adjustment"] > 0
    assert two_for_one["give"]["stud_premium_adjustment"] > 0
    assert two_for_one["positional_impact"]["roster_legal_after"] is False

    overlap = calculate_trade_value(["p_0102"], ["p_0102"])
    assert overlap["status"] == "error"
    assert overlap["recovery_hint"]


def test_mock_provider_mutations_stay_in_memory_and_reset() -> None:
    league_file = DATA_DIR / "mock_league.json"
    before_hash = hashlib.sha256(league_file.read_bytes()).hexdigest()

    pending = submit_waiver_claim(
        add_player_id="p_9004", drop_player_id="p_0110", faab_bid=18, target_slot="ACTIVE"
    )
    token = get_hitl_gate().approve(pending["action_id"])
    done = submit_waiver_claim(
        add_player_id="p_9004",
        drop_player_id="p_0110",
        faab_bid=18,
        target_slot="ACTIVE",
        approval_token=token,
    )
    assert done["status"] == "submitted"
    provider = get_provider()
    assert isinstance(provider, MockProvider)
    assert len(provider.list_transactions()) == 1

    provider.reset()
    assert provider.list_transactions() == []
    team = provider.get_team_roster("team_01")
    assert team is not None and team.faab_remaining == 62
    assert hashlib.sha256(league_file.read_bytes()).hexdigest() == before_hash


def test_sleeper_provider_is_strictly_read_only() -> None:
    sleeper = SleeperProvider(league_id="123456789012345678")
    assert sleeper.is_read_only is True
    with pytest.raises(ReadOnlyProviderError):
        sleeper.record_waiver_claim({"add_player_id": "p_9004"})
    with pytest.raises(ReadOnlyProviderError):
        sleeper.record_trade_proposal({"to_team_id": "team_02"})
