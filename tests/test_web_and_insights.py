"""Tests for the read-only insights tool and the FastAPI War Room UI server."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from agent.tools.insights_tools import GetMatchupAndNewsInput, get_matchup_and_news
from web.server import create_app


def test_get_matchup_and_news_tool_and_strict_schema() -> None:
    with pytest.raises(ValidationError):
        GetMatchupAndNewsInput.model_validate({"unexpected": True})

    res = get_matchup_and_news(player_ids=["p_0102", "p_9004"], news_limit=5)
    assert res["status"] == "ok"
    assert res["is_synthetic"] is True
    assert len(res["player_insights"]) == 2
    assert len(res["week9_slate"]) == 6
    assert res["fantasy_matchup"]["opponent_team_id"] == "team_06"
    cole = res["player_insights"][0]
    assert cole["dvp_rank"] is not None and 1 <= cole["dvp_rank"] <= 16
    assert cole["floor_week"] < cole["projected_points_week"] < cole["ceiling_week"]

    err = get_matchup_and_news(player_ids=["p_9999"])
    assert err["status"] == "error"
    assert err["error_code"] == "PLAYER_NOT_FOUND"
    assert err["recovery_hint"]


def test_web_bootstrap_static_and_avatars() -> None:
    client = TestClient(create_app(in_memory=True))

    home = client.get("/")
    assert home.status_code == 200
    assert "Gridiron War Room" in home.text

    health = client.get("/api/health").json()
    assert health["status"] == "ok"
    assert health["data_mode"] == "mock"

    boot = client.get("/api/bootstrap").json()
    assert len(boot["teams"]) == 10
    assert len(boot["waiver_pool"]) == 16
    assert len(boot["franchises"]) == 16
    assert len(boot["week9_games"]) == 6
    assert len(boot["news"]) >= 10
    assert boot["meta"]["featured_avatar_count"] == 12
    assert "approval_token_hash" not in str(boot["hitl_actions"])

    av = client.get("/static/avatars/p_0102.jpg")
    assert av.status_code == 200
    assert av.headers["content-type"].startswith("image/jpeg")


def test_web_lineup_swap_and_optimize() -> None:
    client = TestClient(create_app(in_memory=True))

    # Preview optimize boosts projected points by benching OUT/BYE starters.
    prev = client.post("/api/lineup/optimize", json={"mode": "projected", "apply": False}).json()
    assert prev["delta"] > 0
    assert len(prev["changes"]) >= 2

    applied = client.post("/api/lineup/optimize", json={"mode": "projected", "apply": True}).json()
    assert applied["applied"] is True
    boot = client.get("/api/bootstrap").json()
    crit = [a for a in boot["user_alerts"] if a["severity"] == "CRITICAL"]
    assert crit == []

    # Illegal swap (QB into RB slot) rejected with 400.
    bad = client.post("/api/lineup/swap", json={"player_a_id": "p_0101", "player_b_id": "p_0102"})
    assert bad.status_code == 400

    # Reset restores original slots.
    assert client.post("/api/lineup/reset").json()["lineup_overrides"] == {}


def test_web_waiver_trade_hitl_and_sandbox_reset() -> None:
    client = TestClient(create_app(in_memory=True))

    # Preview blocks undroppable drop.
    blocked = client.post(
        "/api/waivers/preview",
        json={"add_player_id": "p_9004", "drop_player_id": "p_0102", "faab_bid": 18},
    ).json()
    assert blocked["allowed"] is False

    # Staging rejects extra approval_token field (cannot bypass HITL).
    bypass = client.post(
        "/api/waivers/stage",
        json={"add_player_id": "p_9004", "drop_player_id": "p_0110", "faab_bid": 18, "approval_token": "tok_fake"},
    )
    assert bypass.status_code == 422

    # Valid stage -> pending -> approve -> FAAB deducted (62 -> 44).
    staged = client.post(
        "/api/waivers/stage",
        json={"add_player_id": "p_9004", "drop_player_id": "p_0110", "faab_bid": 18, "target_slot": "ACTIVE"},
    ).json()
    assert staged["status"] == "pending_approval"
    action_id = staged["action_id"]

    approved = client.post(f"/api/hitl/{action_id}/approve", json={"reason": "UI test"}).json()
    assert approved["result"]["status"] == "submitted"
    assert approved["result"]["faab_remaining_after"] == 44
    assert all("approval_token_hash" not in a for a in approved["hitl_actions"])

    # Trade evaluation & suggestions.
    ev = client.post(
        "/api/trades/evaluate",
        json={"give_player_ids": ["p_0102"], "receive_player_ids": ["p_0202"], "partner_team_id": "team_02"},
    ).json()
    assert ev["valuation"]["verdict"] == "LOPSIDED_REJECT"
    assert ev["policy"]["allowed"] is False

    sugs = client.get("/api/trades/suggestions").json()["suggestions"]
    assert len(sugs) >= 3

    # Stage & reject a fair trade.
    ts = client.post(
        "/api/trades/stage",
        json={"to_team_id": "team_02", "give_player_ids": ["p_0105"], "receive_player_ids": ["p_0202"]},
    ).json()
    assert ts["status"] == "pending_approval"
    rej = client.post(f"/api/hitl/{ts['action_id']}/reject", json={}).json()
    assert rej["result"]["status"] == "rejected"

    # Reset restores FAAB to 62 and clears transactions.
    assert client.post("/api/sandbox/reset").json()["status"] == "ok"
    boot = client.get("/api/bootstrap").json()
    t1 = next(t for t in boot["teams"] if t["team_id"] == "team_01")
    assert t1["faab_remaining"] == 62
    assert boot["transactions"] == []


def test_web_preferences_telemetry_and_sse_control(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "FALSE")
    client = TestClient(create_app(in_memory=True))

    pref = client.post(
        "/api/preferences",
        json={
            "strategy": "rebuild",
            "watchlist": ["p_9004"],
            "untouchables": ["p_0102"],
            "note": "Email coach@example.com before deadline.",
        },
    ).json()
    assert pref["preferences"]["strategy"] == "rebuild"
    assert "p_9004" in pref["preferences"]["watchlist"]
    assert "coach@example.com" not in str(pref["memory_notes"])

    # SSE stream handles control command and emits done frame.
    resp = client.post("/api/chat/stream", json={"message": "pending"})
    assert resp.status_code == 200
    assert "event: done" in resp.text
    assert "No pending HITL actions" in resp.text

    # SSE stream reports PII scrubbing and keeps email out of telemetry.
    resp2 = client.post("/api/chat/stream", json={"message": "Ping gm.secret@example.com"})
    assert '"pii_redacted_input": true' in resp2.text

    tel = client.get("/api/telemetry").json()
    assert len(tel["traces"]) >= 1
    assert "gm.secret@example.com" not in str(tel)
