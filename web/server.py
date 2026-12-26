"""FastAPI server powering the Fantasy Football War Room dashboard UI.

Wraps the existing ADK :class:`~agent.agent.WarRoomRunner`, strict-schema tools,
:class:`~agent.tools.providers.FantasyDataProvider`,
:class:`~agent.guardrails.hitl.HITLGate`,
:class:`~agent.memory.session_store.SQLiteSessionStore`, and OpenTelemetry
in-memory span exporter with zero duplicated business logic.

Run locally:
    war-room-ui
    # or: python -m web.server --port 8080
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import threading
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from agent.agent import (
    COORDINATOR_MODEL,
    WarRoomRunner,
    _has_llm_credentials,
    runtime_config,
)
from agent.guardrails.hitl import PendingAction, get_hitl_gate, reset_hitl_gate
from agent.guardrails.policy_plugin import (
    evaluate_trade_proposal_policy,
    evaluate_waiver_claim_policy,
)
from agent.observability.logger import StructuredJsonFormatter, configure_logging, get_logger
from agent.observability.pii_redactor import contains_pii, redact_text
from agent.observability.tracing import (
    clear_recorded_spans,
    configure_tracing,
    get_recorded_spans,
    query_span,
)
from agent.sub_agents import ROSTER_MODEL, SCOUT_MODEL, TRADE_MODEL
from agent.tools.insights_tools import get_week9_matchup_for, load_mock_insights
from agent.tools.league_tools import get_waiver_pool, submit_waiver_claim
from agent.tools.providers import MockProvider, get_provider
from agent.tools.schemas import Player, TeamRoster, TradeFormat, WaiverTargetSlot
from agent.tools.trade_tools import (
    TradeValuationError,
    calculate_trade_value,
    compute_trade_valuation,
    submit_trade_proposal,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
AVATARS_DIR = STATIC_DIR / "avatars"
DEFAULT_USER_ID = "manager_01"
DEFAULT_SESSION_ID = "web_war_room"

_logger = get_logger("web")
_RING_MARKER = "_war_room_ui_ring_handler"
_SLOT_ORDER = ["QB", "RB", "WR", "TE", "FLEX", "K", "DEF", "BN", "IR"]
_FLEX_POSITIONS = frozenset({"RB", "WR", "TE"})
_AGENT_MODELS = {
    "war_room_coordinator": COORDINATOR_MODEL,
    "scout_agent": SCOUT_MODEL,
    "trade_agent": TRADE_MODEL,
    "roster_agent": ROSTER_MODEL,
}


class _LogRingHandler(logging.Handler):
    """Thread-safe ring buffer capturing PII-redacted structured JSON log records."""

    def __init__(self, maxlen: int = 300) -> None:
        super().__init__(level=logging.INFO)
        self._lock = threading.RLock()
        self._records: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self.setFormatter(StructuredJsonFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw = self.format(record)
            parsed = json.loads(raw)
        except Exception:
            return
        with self._lock:
            self._records.append(parsed)

    def recent(
        self,
        *,
        limit: int = 100,
        trace_id: str | None = None,
        event_type: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._records)
        if trace_id:
            items = [r for r in items if r.get("trace_id") == trace_id]
        if event_type:
            items = [r for r in items if r.get("event_type") == event_type]
        return list(reversed(items[-limit:]))

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


def _attach_log_ring() -> _LogRingHandler:
    configure_logging()
    root = logging.getLogger("war_room")
    for h in root.handlers:
        if getattr(h, _RING_MARKER, False) and isinstance(h, _LogRingHandler):
            return h
    handler = _LogRingHandler(maxlen=300)
    setattr(handler, _RING_MARKER, True)
    root.addHandler(handler)
    return handler


def _serialize_traces(*, limit: int = 20, trace_id_filter: str | None = None) -> list[dict[str, Any]]:
    spans = get_recorded_spans()
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sp in spans:
        ctx = sp.context
        if ctx is None:
            continue
        tid = f"{ctx.trace_id:032x}"
        if trace_id_filter and tid != trace_id_filter:
            continue
        sid = f"{ctx.span_id:016x}"
        parent_id = f"{sp.parent.span_id:016x}" if sp.parent is not None else None
        start_ns = int(sp.start_time or 0)
        end_ns = int(sp.end_time or start_ns)
        attrs = dict(sp.attributes or {})
        grouped[tid].append(
            {
                "trace_id": tid,
                "span_id": sid,
                "parent_span_id": parent_id,
                "name": sp.name,
                "kind": str(attrs.get("war_room.span_kind", "internal")),
                "status": sp.status.status_code.name if sp.status else "UNSET",
                "start_ns": start_ns,
                "end_ns": end_ns,
                "duration_ms": round(max(0, end_ns - start_ns) / 1_000_000.0, 2),
                "attributes": attrs,
            }
        )

    traces: list[dict[str, Any]] = []
    for tid, items in grouped.items():
        items.sort(key=lambda x: x["start_ns"])
        root_start = items[0]["start_ns"]
        root_end = max(x["end_ns"] for x in items)
        total_ms = round(max(0, root_end - root_start) / 1_000_000.0, 2)
        for it in items:
            it["offset_ms"] = round(max(0, it["start_ns"] - root_start) / 1_000_000.0, 2)
        root_span = next((x for x in items if x["parent_span_id"] is None), items[0])
        traces.append(
            {
                "trace_id": tid,
                "root_name": root_span["name"],
                "start_ns": root_start,
                "duration_ms": total_ms,
                "span_count": len(items),
                "has_error": any(x["status"] == "ERROR" for x in items),
                "spans": items,
            }
        )
    traces.sort(key=lambda t: t["start_ns"], reverse=True)
    return traces[:limit]


def _serialize_hitl_action(action: PendingAction) -> dict[str, Any]:
    return action.model_dump(mode="json", exclude={"approval_token_hash"})


def _available_avatar_ids() -> set[str]:
    if not AVATARS_DIR.is_dir():
        return set()
    return {p.stem for p in AVATARS_DIR.glob("*.jpg") if p.is_file()}


def _avatar_url_for(player_id: str, *, avatar_ids: set[str], data_mode: str) -> str | None:
    if player_id in avatar_ids:
        return f"/static/avatars/{player_id}.jpg"
    if data_mode == "sleeper" and player_id.isdigit():
        return f"https://sleepercdn.com/content/nfl/players/thumb/{player_id}.jpg"
    return None


def _slot_accepts(slot: str, player: Player, ir_eligible_statuses: set[str]) -> bool:
    if slot == "BN":
        return True
    if slot == "IR":
        return player.status in ir_eligible_statuses
    if slot == "FLEX":
        return player.position in _FLEX_POSITIONS
    return player.position == slot


def _parse_record(record: str) -> tuple[int, int]:
    parts = record.split("-")
    try:
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return 0, 0


def _win_probability(proj_a: float, proj_b: float) -> int:
    """Logistic fantasy H2H win probability (%) from projected starter totals."""
    diff = proj_a - proj_b
    prob = 1.0 / (1.0 + math.exp(-diff / 14.0))
    return max(5, min(95, int(round(prob * 100))))


# ---------------------------------------------------------------------------
# Request models (strict)
# ---------------------------------------------------------------------------


class _StrictReq(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LineupSwapRequest(_StrictReq):
    player_a_id: str = Field(min_length=1, max_length=64)
    player_b_id: str = Field(min_length=1, max_length=64)


class LineupOptimizeRequest(_StrictReq):
    mode: Literal["projected", "floor", "ceiling"] = "projected"
    apply: bool = False


class WaiverRequest(_StrictReq):
    add_player_id: str = Field(min_length=1, max_length=64)
    drop_player_id: str | None = Field(default=None, max_length=64)
    team_id: str = Field(default="team_01", max_length=64)
    faab_bid: int = Field(default=0, ge=0, le=10000)
    target_slot: WaiverTargetSlot = "BN"
    reason: str = Field(default="", max_length=500)


class TradeEvaluateRequest(_StrictReq):
    give_player_ids: list[str] = Field(min_length=1, max_length=5)
    receive_player_ids: list[str] = Field(min_length=1, max_length=5)
    team_id: str = Field(default="team_01", max_length=64)
    partner_team_id: str | None = Field(default=None, max_length=64)
    trade_format: TradeFormat = "1qb_ppr"
    acknowledge_lopsided: bool = False


class TradeStageRequest(_StrictReq):
    to_team_id: str = Field(min_length=1, max_length=64)
    give_player_ids: list[str] = Field(min_length=1, max_length=5)
    receive_player_ids: list[str] = Field(min_length=1, max_length=5)
    from_team_id: str = Field(default="team_01", max_length=64)
    message: str = Field(default="", max_length=500)
    acknowledge_lopsided: bool = False


class HITLDecisionRequest(_StrictReq):
    reason: str = Field(default="", max_length=300)
    user_id: str = Field(default=DEFAULT_USER_ID, max_length=64)
    session_id: str = Field(default=DEFAULT_SESSION_ID, max_length=64)


class PreferencesRequest(_StrictReq):
    user_id: str = Field(default=DEFAULT_USER_ID, max_length=64)
    strategy: Literal["win_now", "balanced", "rebuild"] | None = None
    faab_style: Literal["conservative", "balanced", "aggressive"] | None = None
    risk_tolerance: Literal["conservative", "balanced", "aggressive"] | None = None
    watchlist: list[str] | None = None
    untouchables: list[str] | None = None
    note: str | None = Field(default=None, max_length=400)


class ChatRequest(_StrictReq):
    message: str = Field(min_length=1, max_length=4000)
    user_id: str = Field(default=DEFAULT_USER_ID, max_length=64)
    session_id: str = Field(default=DEFAULT_SESSION_ID, max_length=64)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(*, in_memory: bool = False) -> FastAPI:
    """Create and configure the War Room FastAPI application."""
    current_exporter = os.getenv("OTEL_EXPORTER", "none").strip().lower()
    if current_exporter in {"", "none", "memory"}:
        configure_tracing(exporter="memory", force=True)

    log_ring = _attach_log_ring()
    runner = WarRoomRunner(in_memory=in_memory)
    lineup_lock = threading.RLock()
    lineup_overrides: dict[str, str] = {}

    app = FastAPI(
        title="Fantasy Football War Room UI",
        version="0.1.0",
        description="Interactive GM dashboard and AI Copilot backed by ADK-Python.",
    )
    app.state.runner = runner
    app.state.log_ring = log_ring

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _effective_slot(team_id: str, user_team_id: str, player: Player) -> str:
        if team_id != user_team_id:
            return player.roster_slot
        with lineup_lock:
            return lineup_overrides.get(player.player_id, player.roster_slot)

    def _compute_alerts_for_team(
        team: TeamRoster,
        *,
        user_team_id: str,
        current_week: int,
        roster_settings: Any,
        weather_by_team: dict[str, dict[str, Any]],
        bye_teams: set[str],
    ) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        active_count = 0
        ir_count = 0
        ir_eligible = set(roster_settings.ir_eligible_statuses)
        for p in team.players:
            slot = _effective_slot(team.team_id, user_team_id, p)
            is_starter = slot not in {"BN", "IR"}
            if slot == "IR":
                ir_count += 1
                if p.status not in ir_eligible:
                    alerts.append(
                        {
                            "severity": "CRITICAL",
                            "code": "INELIGIBLE_IN_IR",
                            "player_id": p.player_id,
                            "player_name": p.name,
                            "message": f"{p.name} ({p.player_id}) is {p.status} and no longer eligible for an IR slot.",
                        }
                    )
                continue
            active_count += 1
            on_bye = p.bye_week == current_week or p.nfl_team in bye_teams
            if is_starter and p.status in {"OUT", "IR", "PUP"}:
                alerts.append(
                    {
                        "severity": "CRITICAL",
                        "code": "STARTER_OUT",
                        "player_id": p.player_id,
                        "player_name": p.name,
                        "message": f"{p.name} ({p.player_id}, {p.position}, slot={slot}) is {p.status} for Week {current_week}"
                        + (" (not IR-eligible)." if p.status not in ir_eligible else "."),
                    }
                )
            elif is_starter and on_bye:
                alerts.append(
                    {
                        "severity": "CRITICAL",
                        "code": "STARTER_ON_BYE",
                        "player_id": p.player_id,
                        "player_name": p.name,
                        "message": f"{p.name} ({p.player_id}, {p.position}, slot={slot}) is on a Week {current_week} bye ({p.nfl_team}).",
                    }
                )
            elif p.status in {"QUESTIONABLE", "DOUBTFUL"} and is_starter:
                alerts.append(
                    {
                        "severity": "WARNING",
                        "code": f"PLAYER_{p.status}",
                        "player_id": p.player_id,
                        "player_name": p.name,
                        "message": f"{p.name} ({p.player_id}, {p.position}, slot={slot}) is {p.status} (not IR-eligible); monitor before kickoff.",
                    }
                )
            elif not is_starter and on_bye:
                alerts.append(
                    {
                        "severity": "INFO",
                        "code": "BENCH_ON_BYE",
                        "player_id": p.player_id,
                        "player_name": p.name,
                        "message": f"{p.name} ({p.player_id}, {p.position}, BN) is on a Week {current_week} bye ({p.nfl_team}).",
                    }
                )

            wx = weather_by_team.get(p.nfl_team)
            if wx and wx["risk_level"] in {"SEVERE", "HIGH"}:
                alerts.append(
                    {
                        "severity": "WARNING" if is_starter else "INFO",
                        "code": f"WEATHER_{wx['risk_level']}",
                        "player_id": p.player_id,
                        "player_name": p.name,
                        "message": f"{p.name} ({p.nfl_team}, {slot}) faces {wx['risk_level']} weather: {wx['conditions']} ({wx['wind_mph']} mph wind).",
                    }
                )

        if active_count >= roster_settings.max_active_roster:
            alerts.append(
                {
                    "severity": "INFO",
                    "code": "ACTIVE_ROSTER_FULL",
                    "player_id": None,
                    "player_name": None,
                    "message": f"Active roster is full ({active_count}/{roster_settings.max_active_roster}). Adding to an active/bench slot requires a drop.",
                }
            )
        if ir_count >= roster_settings.ir_slots:
            alerts.append(
                {
                    "severity": "INFO",
                    "code": "IR_SLOT_FULL",
                    "player_id": None,
                    "player_name": None,
                    "message": f"IR slots are full ({ir_count}/{roster_settings.ir_slots}).",
                }
            )
        sev_rank = {"CRITICAL": 0, "WARNING": 1, "INFO": 2}
        alerts.sort(key=lambda a: sev_rank.get(a["severity"], 3))
        return alerts

    def _build_bootstrap(user_id: str, session_id: str) -> dict[str, Any]:
        provider = get_provider()
        league = provider.get_league()
        inj_report = provider.get_injury_report()
        waiver_data = provider.get_waiver_pool()
        insights = load_mock_insights() if provider.is_synthetic else {}
        avatar_ids = _available_avatar_ids()

        inj_by_player = {i.player_id: i.model_dump(mode="json") for i in inj_report.injuries}
        weather_list = [w.model_dump(mode="json") for w in inj_report.weather_reports]
        weather_by_team: dict[str, dict[str, Any]] = {}
        for w in weather_list:
            weather_by_team[w["home_team"]] = w
            weather_by_team[w["away_team"]] = w
        bye_teams = set(inj_report.bye_teams)
        player_insights = insights.get("players", {})
        team_meta = insights.get("team_meta", {})
        ir_eligible = set(league.roster_settings.ir_eligible_statuses)

        def enrich_player(raw: dict[str, Any], *, owner_team_id: str | None, slot: str | None) -> dict[str, Any]:
            pid = raw["player_id"]
            pos = raw["position"]
            nfl = raw["nfl_team"]
            tv = waiver_data.trade_values.get(pid)
            tv_dict = tv.model_dump(mode="json") if tv else {
                "player_id": pid,
                "player_name": raw["name"],
                "position": pos,
                "value_1qb_ppr": raw.get("trade_value", 0),
                "value_2qb_ppr": int(round(raw.get("trade_value", 0) * (1.38 if pos == "QB" else 0.96))),
                "tier": 6,
                "positional_rank": f"{pos}—",
                "trend_30d": 0,
            }
            ins = player_insights.get(pid, {})
            trend_30d = int(tv_dict.get("trend_30d") or ins.get("value_trend_30d") or 0)
            on_bye = raw.get("bye_week") == league.current_week or nfl in bye_teams
            matchup = (
                get_week9_matchup_for(insights, nfl, pos, week=league.current_week)
                if insights
                else {"opponent": None, "home": None, "is_bye": on_bye, "label": "BYE" if on_bye else "—", "dvp": None}
            )
            return {
                **raw,
                "roster_slot": slot if slot is not None else raw.get("roster_slot", "FA"),
                "original_slot": raw.get("roster_slot", "FA"),
                "owner_team_id": owner_team_id,
                "on_bye_this_week": on_bye,
                "ir_eligible": raw.get("status") in ir_eligible,
                "avatar_url": _avatar_url_for(pid, avatar_ids=avatar_ids, data_mode=provider.mode),
                "valuation": {**tv_dict, "trend_30d": trend_30d},
                "injury": inj_by_player.get(pid),
                "weather": weather_by_team.get(nfl),
                "matchup": matchup,
                "insight": ins,
            }

        enriched_teams: list[dict[str, Any]] = []
        pos_totals_all: dict[str, dict[str, int]] = defaultdict(dict)
        for t in league.teams:
            players_enriched = []
            pos_counts: dict[str, int] = defaultdict(int)
            pos_values: dict[str, int] = defaultdict(int)
            active_count = 0
            ir_count = 0
            proj_starters = 0.0
            floor_starters = 0.0
            ceil_starters = 0.0
            total_val = 0

            for p in t.players:
                eff_slot = _effective_slot(t.team_id, league.user_team_id, p)
                ep = enrich_player(p.model_dump(mode="json"), owner_team_id=t.team_id, slot=eff_slot)
                players_enriched.append(ep)
                total_val += int(ep["valuation"]["value_1qb_ppr"])
                pos_values[p.position] += int(ep["valuation"]["value_1qb_ppr"])
                if eff_slot == "IR":
                    ir_count += 1
                else:
                    active_count += 1
                    pos_counts[p.position] += 1
                    if eff_slot != "BN":
                        proj_starters += float(p.projected_points_week)
                        floor_starters += float(ep["insight"].get("floor_week", p.projected_points_week * 0.6))
                        ceil_starters += float(ep["insight"].get("ceiling_week", p.projected_points_week * 1.4))

            players_enriched.sort(
                key=lambda x: (
                    _SLOT_ORDER.index(x["roster_slot"]) if x["roster_slot"] in _SLOT_ORDER else 99,
                    -float(x.get("projected_points_week", 0.0)),
                    -int(x.get("trade_value", 0)),
                )
            )
            for pos in ("QB", "RB", "WR", "TE", "K", "DEF"):
                pos_totals_all[pos][t.team_id] = pos_values.get(pos, 0)

            wins, losses = _parse_record(t.record)
            extra = team_meta.get(t.team_id, {})
            enriched_teams.append(
                {
                    "team_id": t.team_id,
                    "team_name": t.team_name,
                    "manager_handle": t.manager_handle,
                    "record": t.record,
                    "wins": wins,
                    "losses": losses,
                    "points_for": round(t.points_for, 1),
                    "points_against": extra.get("points_against"),
                    "streak": extra.get("streak", "—"),
                    "playoff_odds_pct": extra.get("playoff_odds_pct"),
                    "faab_remaining": t.faab_remaining,
                    "waiver_priority": t.waiver_priority,
                    "active_count": active_count,
                    "ir_count": ir_count,
                    "position_counts": dict(pos_counts),
                    "position_values": dict(pos_values),
                    "total_trade_value": total_val,
                    "projected_starters_total": round(proj_starters, 1),
                    "floor_starters_total": round(floor_starters, 1),
                    "ceiling_starters_total": round(ceil_starters, 1),
                    "players": players_enriched,
                }
            )

        # Compute standings rank, positional ranks (1=strongest), and composite power score.
        by_standing = sorted(enriched_teams, key=lambda x: (-x["wins"], -x["points_for"]))
        for idx, tm in enumerate(by_standing, start=1):
            tm["standing_rank"] = idx

        pos_ranks_by_team: dict[str, dict[str, int]] = defaultdict(dict)
        for pos, mapping in pos_totals_all.items():
            for idx, (tid, _) in enumerate(sorted(mapping.items(), key=lambda kv: -kv[1]), start=1):
                pos_ranks_by_team[tid][pos] = idx

        max_pf = max((tm["points_for"] for tm in enriched_teams), default=1.0) or 1.0
        max_val = max((tm["total_trade_value"] for tm in enriched_teams), default=1) or 1
        for tm in enriched_teams:
            tm["position_ranks"] = pos_ranks_by_team[tm["team_id"]]
            games = max(1, tm["wins"] + tm["losses"])
            win_pct = tm["wins"] / games
            tm["power_score"] = round(
                (0.40 * (tm["points_for"] / max_pf) + 0.35 * (tm["total_trade_value"] / max_val) + 0.25 * win_pct)
                * 100.0,
                1,
            )
        for idx, tm in enumerate(sorted(enriched_teams, key=lambda x: -x["power_score"]), start=1):
            tm["power_rank"] = idx

        # Enrich waiver pool via the real tool (preserves risk_flags & weather_summary).
        wp_res = get_waiver_pool(limit=50, sort_by="projected_points_week")
        waiver_enriched = [
            enrich_player(wp, owner_team_id=None, slot="FA")
            for wp in (wp_res.get("players", []) if wp_res.get("status") == "ok" else [])
        ]

        # Enrich fantasy H2H matchups with live projected totals & win probability.
        team_lookup = {tm["team_id"]: tm for tm in enriched_teams}
        h2h_matchups = []
        for fm in insights.get("fantasy_matchups_week9", []):
            ht = team_lookup.get(fm["home_team_id"])
            at = team_lookup.get(fm["away_team_id"])
            if not ht or not at:
                continue
            hp = ht["projected_starters_total"]
            ap = at["projected_starters_total"]
            h_win = _win_probability(hp, ap)
            h2h_matchups.append(
                {
                    **fm,
                    "home_projected": hp,
                    "away_projected": ap,
                    "home_win_prob": h_win,
                    "away_win_prob": 100 - h_win,
                }
            )

        user_team_raw = provider.get_team_roster(league.user_team_id)
        user_alerts = (
            _compute_alerts_for_team(
                user_team_raw,
                user_team_id=league.user_team_id,
                current_week=league.current_week,
                roster_settings=league.roster_settings,
                weather_by_team=weather_by_team,
                bye_teams=bye_teams,
            )
            if user_team_raw
            else []
        )

        prefs = runner.session_store.get_preferences(user_id)
        notes = runner.session_store.get_memory_notes(user_id, limit=20)
        summary = runner.session_store.get_summary(session_id)
        gate = get_hitl_gate()
        hitl_actions = [_serialize_hitl_action(a) for a in reversed(gate.list_actions())]

        with lineup_lock:
            overrides_copy = dict(lineup_overrides)

        return {
            "meta": {
                "data_mode": provider.mode,
                "is_synthetic": provider.is_synthetic,
                "is_read_only": provider.is_read_only,
                "season": league.season,
                "current_week": league.current_week,
                "league_name": league.league_name,
                "user_team_id": league.user_team_id,
                "roster_settings": league.roster_settings.model_dump(mode="json"),
                "replacement_level_value": waiver_data.replacement_level_value,
                "has_llm_credentials": _has_llm_credentials(),
                "api_key_source": runtime_config.api_key_source,
                "models": dict(_AGENT_MODELS),
                "dvp_scale_note": insights.get("dvp_scale_note", ""),
                "featured_avatar_count": len(avatar_ids),
            },
            "franchises": insights.get("franchises", {}),
            "week9_games": insights.get("week9_games", []),
            "team_schedule": insights.get("team_schedule", {}),
            "fantasy_matchups": h2h_matchups,
            "teams": enriched_teams,
            "user_alerts": user_alerts,
            "waiver_pool": waiver_enriched,
            "injuries": [i.model_dump(mode="json") for i in inj_report.injuries],
            "weather_reports": weather_list,
            "bye_teams": sorted(bye_teams),
            "news": insights.get("news", []),
            "hitl_actions": hitl_actions,
            "transactions": list(reversed(provider.list_transactions())),
            "preferences": {
                "strategy": prefs.get("strategy", "win_now"),
                "faab_style": prefs.get("faab_style", "balanced"),
                "risk_tolerance": prefs.get("risk_tolerance", "balanced"),
                "watchlist": list(prefs.get("watchlist", []) or []),
                "untouchables": list(prefs.get("untouchables", []) or []),
                "raw": prefs,
            },
            "memory_notes": notes,
            "session_summary": summary,
            "lineup_overrides": overrides_copy,
        }

    # ------------------------------------------------------------------
    # Routes
    # ------------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        provider = get_provider()
        return {
            "status": "ok",
            "data_mode": provider.mode,
            "is_synthetic": provider.is_synthetic,
            "has_llm_credentials": _has_llm_credentials(),
            "api_key_source": runtime_config.api_key_source,
            "models": dict(_AGENT_MODELS),
        }

    @app.get("/api/bootstrap")
    async def bootstrap(
        user_id: str = Query(default=DEFAULT_USER_ID),
        session_id: str = Query(default=DEFAULT_SESSION_ID),
    ) -> dict[str, Any]:
        return _build_bootstrap(user_id, session_id)

    @app.post("/api/lineup/swap")
    async def lineup_swap(req: LineupSwapRequest) -> dict[str, Any]:
        provider = get_provider()
        league = provider.get_league()
        team = provider.get_team_roster(league.user_team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="User team not found.")
        by_id = {p.player_id: p for p in team.players}
        pa = by_id.get(req.player_a_id)
        pb = by_id.get(req.player_b_id)
        if pa is None or pb is None or pa.player_id == pb.player_id:
            raise HTTPException(status_code=400, detail="Select two distinct players on your roster.")

        ir_eligible = set(league.roster_settings.ir_eligible_statuses)
        slot_a = _effective_slot(team.team_id, league.user_team_id, pa)
        slot_b = _effective_slot(team.team_id, league.user_team_id, pb)
        if not _slot_accepts(slot_b, pa, ir_eligible) or not _slot_accepts(slot_a, pb, ir_eligible):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot swap {pa.name} ({pa.position}, {slot_a}) with {pb.name} ({pb.position}, {slot_b}).",
            )
        with lineup_lock:
            lineup_overrides[pa.player_id] = slot_b
            lineup_overrides[pb.player_id] = slot_a
            if lineup_overrides[pa.player_id] == pa.roster_slot:
                lineup_overrides.pop(pa.player_id, None)
            if lineup_overrides[pb.player_id] == pb.roster_slot:
                lineup_overrides.pop(pb.player_id, None)
            current = dict(lineup_overrides)
        return {
            "status": "ok",
            "message": f"Swapped {pa.name} ({slot_b}) ↔ {pb.name} ({slot_a}).",
            "lineup_overrides": current,
        }

    @app.post("/api/lineup/optimize")
    async def lineup_optimize(req: LineupOptimizeRequest) -> dict[str, Any]:
        provider = get_provider()
        league = provider.get_league()
        team = provider.get_team_roster(league.user_team_id)
        if team is None:
            raise HTTPException(status_code=404, detail="User team not found.")
        insights = load_mock_insights() if provider.is_synthetic else {}
        p_ins = insights.get("players", {})
        bye_teams = set(provider.get_injury_report().bye_teams)

        def score(p: Player) -> float:
            if p.status in {"OUT", "IR", "PUP"} or p.bye_week == league.current_week or p.nfl_team in bye_teams:
                return -1.0
            ins = p_ins.get(p.player_id, {})
            if req.mode == "floor":
                return float(ins.get("floor_week", p.projected_points_week * 0.6))
            if req.mode == "ceiling":
                return float(ins.get("ceiling_week", p.projected_points_week * 1.4))
            return float(p.projected_points_week)

        def display_val(p: Player) -> float:
            return max(0.0, score(p))

        active_players = [
            p for p in team.players if _effective_slot(team.team_id, league.user_team_id, p) != "IR"
        ]
        before_total = round(
            sum(
                display_val(p)
                for p in active_players
                if _effective_slot(team.team_id, league.user_team_id, p) != "BN"
            ),
            1,
        )

        remaining = list(active_players)
        assigned: dict[str, str] = {}
        starters_cfg = league.roster_settings.starters

        # Fill dedicated positional slots first, then FLEX.
        for slot in ("QB", "RB", "WR", "TE", "K", "DEF"):
            need = int(starters_cfg.get(slot, 0))
            cands = sorted([p for p in remaining if p.position == slot], key=score, reverse=True)
            for p in cands[:need]:
                assigned[p.player_id] = slot
                remaining.remove(p)

        flex_need = int(starters_cfg.get("FLEX", 0))
        flex_cands = sorted(
            [p for p in remaining if p.position in _FLEX_POSITIONS],
            key=score,
            reverse=True,
        )
        for p in flex_cands[:flex_need]:
            assigned[p.player_id] = "FLEX"
            remaining.remove(p)

        for p in remaining:
            assigned[p.player_id] = "BN"

        after_total = round(sum(display_val(p) for p in active_players if assigned[p.player_id] != "BN"), 1)
        changes = []
        for p in active_players:
            cur_slot = _effective_slot(team.team_id, league.user_team_id, p)
            new_slot = assigned[p.player_id]
            if cur_slot != new_slot:
                changes.append(
                    {
                        "player_id": p.player_id,
                        "name": p.name,
                        "position": p.position,
                        "from_slot": cur_slot,
                        "to_slot": new_slot,
                        "score": display_val(p),
                    }
                )

        if req.apply:
            with lineup_lock:
                for p in active_players:
                    new_slot = assigned[p.player_id]
                    if new_slot == p.roster_slot:
                        lineup_overrides.pop(p.player_id, None)
                    else:
                        lineup_overrides[p.player_id] = new_slot

        return {
            "status": "ok",
            "mode": req.mode,
            "applied": req.apply,
            "before_total": before_total,
            "after_total": after_total,
            "delta": round(after_total - before_total, 1),
            "changes": changes,
        }

    @app.post("/api/lineup/reset")
    async def lineup_reset() -> dict[str, Any]:
        with lineup_lock:
            lineup_overrides.clear()
        return {"status": "ok", "lineup_overrides": {}}

    @app.post("/api/waivers/preview")
    async def waivers_preview(req: WaiverRequest) -> dict[str, Any]:
        provider = get_provider()
        res = evaluate_waiver_claim_policy(
            provider,
            team_id=req.team_id,
            add_player_id=req.add_player_id,
            drop_player_id=req.drop_player_id or None,
            faab_bid=req.faab_bid,
            target_slot=req.target_slot,
        )
        team = provider.get_team_roster(req.team_id)
        faab_before = team.faab_remaining if team else 0
        return {
            "allowed": res.allowed,
            "faab_before": faab_before,
            "faab_after": faab_before - req.faab_bid,
            "violations": [v.model_dump(mode="json") if hasattr(v, "model_dump") else vars(v) for v in res.violations],
            "warnings": [w.model_dump(mode="json") if hasattr(w, "model_dump") else vars(w) for w in res.warnings],
        }

    @app.post("/api/waivers/stage")
    async def waivers_stage(req: WaiverRequest) -> dict[str, Any]:
        # Intentionally never accepts an approval_token: staging MUST pass through HITLGate.
        return submit_waiver_claim(
            add_player_id=req.add_player_id,
            drop_player_id=req.drop_player_id or None,
            team_id=req.team_id,
            faab_bid=req.faab_bid,
            target_slot=req.target_slot,
            reason=req.reason,
            approval_token=None,
        )

    @app.post("/api/trades/evaluate")
    async def trades_evaluate(req: TradeEvaluateRequest) -> dict[str, Any]:
        val = calculate_trade_value(
            give_player_ids=req.give_player_ids,
            receive_player_ids=req.receive_player_ids,
            team_id=req.team_id,
            partner_team_id=req.partner_team_id,
            trade_format=req.trade_format,
        )
        policy_info: dict[str, Any] | None = None
        if val.get("status") == "ok" and req.partner_team_id:
            pol = evaluate_trade_proposal_policy(
                get_provider(),
                from_team_id=req.team_id,
                to_team_id=req.partner_team_id,
                give_player_ids=req.give_player_ids,
                receive_player_ids=req.receive_player_ids,
                acknowledge_lopsided=req.acknowledge_lopsided,
            )
            policy_info = {
                "allowed": pol.allowed,
                "violations": [v.model_dump(mode="json") if hasattr(v, "model_dump") else vars(v) for v in pol.violations],
                "warnings": [w.model_dump(mode="json") if hasattr(w, "model_dump") else vars(w) for w in pol.warnings],
            }
        return {"valuation": val, "policy": policy_info}

    @app.get("/api/trades/suggestions")
    async def trades_suggestions(
        user_id: str = DEFAULT_USER_ID,
        trade_format: TradeFormat = "1qb_ppr",
    ) -> dict[str, Any]:
        """Scan rival teams for balanced, roster-legal surplus-vs-need trade ideas."""
        provider = get_provider()
        league = provider.get_league()
        user_team = provider.get_team_roster(league.user_team_id)
        if user_team is None:
            return {"suggestions": []}

        prefs = runner.session_store.get_preferences(user_id)
        untouchables = set(prefs.get("untouchables", []) or [])
        insights = load_mock_insights() if provider.is_synthetic else {}
        p_ins = insights.get("players", {})
        bye_teams = set(provider.get_injury_report().bye_teams)

        def is_tradeable(p: Player, *, for_user: bool) -> bool:
            if p.position in {"K", "DEF"} or p.roster_slot == "IR":
                return False
            if p.trade_value < 2200:
                return False
            if for_user and p.player_id in untouchables:
                return False
            return True

        user_pool = [p for p in user_team.players if is_tradeable(p, for_user=True)]
        candidates: list[dict[str, Any]] = []

        for rival in league.teams:
            if rival.team_id == user_team.team_id:
                continue
            rival_pool = [
                p
                for p in rival.players
                if is_tradeable(p, for_user=False)
                and p.status == "ACTIVE"
                and p.bye_week != league.current_week
                and p.nfl_team not in bye_teams
            ]
            # 1-for-1 cross-position or Week 9 upgrade deals.
            for up in user_pool:
                for rp in rival_pool:
                    if abs(up.trade_value - rp.trade_value) > 1000:
                        continue
                    if up.position == rp.position and up.status == "ACTIVE" and up.bye_week != league.current_week:
                        continue
                    try:
                        val = compute_trade_valuation(
                            provider,
                            give_player_ids=[up.player_id],
                            receive_player_ids=[rp.player_id],
                            team_id=user_team.team_id,
                            partner_team_id=rival.team_id,
                            trade_format=trade_format,
                        )
                    except TradeValuationError:
                        continue
                    if val.is_lopsided or abs(val.delta_pct) > 12.0 or not val.positional_impact.roster_legal_after:
                        continue
                    pol = evaluate_trade_proposal_policy(
                        provider,
                        from_team_id=user_team.team_id,
                        to_team_id=rival.team_id,
                        give_player_ids=[up.player_id],
                        receive_player_ids=[rp.player_id],
                    )
                    if not pol.allowed:
                        continue

                    # Prioritize WR->RB help (team_01 has 6 WRs and an OUT RB), TE upgrades, & playoff SOS.
                    fit_bonus = 0.0
                    angle = "Balanced Swap"
                    if up.position == "WR" and rp.position == "RB":
                        fit_bonus += 22.0
                        angle = "WR Surplus → Healthy RB"
                    elif up.position == "WR" and rp.position == "TE" and rp.trade_value > 4200:
                        fit_bonus += 14.0
                        angle = "TE Upgrade"
                    elif up.bye_week == league.current_week and rp.bye_week != league.current_week:
                        fit_bonus += 10.0
                        angle = "Week 9 Bye Relief"
                    elif up.position == "RB" and rp.position == "WR":
                        fit_bonus += 6.0
                        angle = "RB → WR Pivot"
                    po_sos = float(p_ins.get(rp.player_id, {}).get("playoff_sos_avg", 8.5))
                    if po_sos >= 11.0:
                        fit_bonus += 6.0
                        if angle == "Balanced Swap":
                            angle = "Playoff SOS Buy"
                    score = val.fairness_score + fit_bonus + (rp.trade_value / 1500.0)
                    candidates.append(
                        {
                            "id": f"sug_{rival.team_id}_{up.player_id}_{rp.player_id}",
                            "partner_team_id": rival.team_id,
                            "partner_team_name": rival.team_name,
                            "partner_record": rival.record,
                            "angle": angle,
                            "give_player_ids": [up.player_id],
                            "receive_player_ids": [rp.player_id],
                            "verdict": val.verdict,
                            "fairness_score": val.fairness_score,
                            "adjusted_delta": val.adjusted_delta,
                            "delta_pct": val.delta_pct,
                            "give_total": val.give.adjusted_value,
                            "receive_total": val.receive.adjusted_value,
                            "rationale": (
                                f"Send {up.name} ({up.position}, {up.trade_value:,}) for healthy "
                                f"{rp.name} ({rp.position}, {rp.trade_value:,}, {rp.projected_points_week:.1f} Wk 9 proj)."
                            ),
                            "_score": score,
                        }
                    )

        # Also include the marquee 2-for-2 blockbuster with team_02 if legal & not untouchable.
        if (
            provider.is_synthetic
            and "p_0102" not in untouchables
            and "p_0110" not in untouchables
            and provider.get_team_roster("team_02") is not None
        ):
            try:
                val2 = compute_trade_valuation(
                    provider,
                    give_player_ids=["p_0102", "p_0110"],
                    receive_player_ids=["p_0202", "p_0204"],
                    team_id=user_team.team_id,
                    partner_team_id="team_02",
                    trade_format=trade_format,
                )
                pol2 = evaluate_trade_proposal_policy(
                    provider,
                    from_team_id=user_team.team_id,
                    to_team_id="team_02",
                    give_player_ids=["p_0102", "p_0110"],
                    receive_player_ids=["p_0202", "p_0204"],
                )
                t2 = provider.get_team_roster("team_02")
                if pol2.allowed and not val2.is_lopsided and t2 is not None:
                    candidates.append(
                        {
                            "id": "sug_team_02_blockbuster",
                            "partner_team_id": "team_02",
                            "partner_team_name": t2.team_name,
                            "partner_record": t2.record,
                            "angle": "2-for-2 Depth Blockbuster",
                            "give_player_ids": ["p_0102", "p_0110"],
                            "receive_player_ids": ["p_0202", "p_0204"],
                            "verdict": val2.verdict,
                            "fairness_score": val2.fairness_score,
                            "adjusted_delta": val2.adjusted_delta,
                            "delta_pct": val2.delta_pct,
                            "give_total": val2.give.adjusted_value,
                            "receive_total": val2.receive.adjusted_value,
                            "rationale": "Turn RB1 Darius Cole + bench WR Trey Holloway into two weekly starters (Bryce Donovan + Quentin Marsh) while staying at 14/14.",
                            "_score": 118.0,
                        }
                    )
            except TradeValuationError:
                pass

        candidates.sort(key=lambda c: -c["_score"])
        picked: list[dict[str, Any]] = []
        per_partner: dict[str, int] = defaultdict(int)
        used_receive: set[str] = set()
        for c in candidates:
            pid = c["partner_team_id"]
            if per_partner[pid] >= 2:
                continue
            rkey = ",".join(sorted(c["receive_player_ids"]))
            if rkey in used_receive:
                continue
            used_receive.add(rkey)
            per_partner[pid] += 1
            picked.append({k: v for k, v in c.items() if k != "_score"})
            if len(picked) >= 6:
                break

        return {"trade_format": trade_format, "suggestions": picked}

    @app.post("/api/trades/stage")
    async def trades_stage(req: TradeStageRequest) -> dict[str, Any]:
        # Intentionally never accepts an approval_token: staging MUST pass through HITLGate.
        return submit_trade_proposal(
            to_team_id=req.to_team_id,
            give_player_ids=req.give_player_ids,
            receive_player_ids=req.receive_player_ids,
            from_team_id=req.from_team_id,
            message=req.message,
            acknowledge_lopsided=req.acknowledge_lopsided,
            approval_token=None,
        )

    @app.post("/api/hitl/{action_id}/approve")
    async def hitl_approve(action_id: str, req: HITLDecisionRequest) -> dict[str, Any]:
        result = runner.approve_and_execute(
            action_id,
            reason=req.reason or "Approved by human manager in War Room UI.",
            user_id=req.user_id,
            session_id=req.session_id,
        )
        return {
            "result": result,
            "hitl_actions": [_serialize_hitl_action(a) for a in reversed(get_hitl_gate().list_actions())],
            "transactions": list(reversed(get_provider().list_transactions())),
        }

    @app.post("/api/hitl/{action_id}/reject")
    async def hitl_reject(action_id: str, req: HITLDecisionRequest) -> dict[str, Any]:
        result = runner.reject_action(
            action_id,
            reason=req.reason or "Rejected by human manager in War Room UI.",
            user_id=req.user_id,
            session_id=req.session_id,
        )
        return {
            "result": result,
            "hitl_actions": [_serialize_hitl_action(a) for a in reversed(get_hitl_gate().list_actions())],
            "transactions": list(reversed(get_provider().list_transactions())),
        }

    @app.post("/api/preferences")
    async def update_preferences(req: PreferencesRequest) -> dict[str, Any]:
        store = runner.session_store
        if req.strategy is not None:
            store.set_preference(req.user_id, "strategy", req.strategy, confidence=1.0, source_session_id="ui")
        if req.faab_style is not None:
            store.set_preference(req.user_id, "faab_style", req.faab_style, confidence=1.0, source_session_id="ui")
        if req.risk_tolerance is not None:
            store.set_preference(req.user_id, "risk_tolerance", req.risk_tolerance, confidence=1.0, source_session_id="ui")
        if req.watchlist is not None:
            store.set_preference(req.user_id, "watchlist", sorted(set(req.watchlist)), confidence=1.0, source_session_id="ui")
        if req.untouchables is not None:
            store.set_preference(req.user_id, "untouchables", sorted(set(req.untouchables)), confidence=1.0, source_session_id="ui")
        if req.note and req.note.strip():
            store.add_memory_note(req.user_id, req.note.strip(), category="manager_note", session_id=DEFAULT_SESSION_ID)

        prefs = store.get_preferences(req.user_id)
        return {
            "status": "ok",
            "preferences": {
                "strategy": prefs.get("strategy", "win_now"),
                "faab_style": prefs.get("faab_style", "balanced"),
                "risk_tolerance": prefs.get("risk_tolerance", "balanced"),
                "watchlist": list(prefs.get("watchlist", []) or []),
                "untouchables": list(prefs.get("untouchables", []) or []),
                "raw": prefs,
            },
            "memory_notes": store.get_memory_notes(req.user_id, limit=20),
        }

    @app.post("/api/sandbox/reset")
    async def sandbox_reset() -> dict[str, Any]:
        provider = get_provider()
        if isinstance(provider, MockProvider):
            provider.reset()
        reset_hitl_gate()
        with lineup_lock:
            lineup_overrides.clear()
        clear_recorded_spans()
        log_ring.clear()
        return {"status": "ok", "message": "Mock league, FAAB, HITL queue, and lineup overrides reset."}

    @app.get("/api/telemetry")
    async def telemetry(
        limit_traces: int = Query(default=15, ge=1, le=50),
        limit_logs: int = Query(default=80, ge=1, le=300),
        trace_id: str | None = Query(default=None),
        event_type: str | None = Query(default=None),
        user_id: str = Query(default=DEFAULT_USER_ID),
        session_id: str = Query(default=DEFAULT_SESSION_ID),
    ) -> dict[str, Any]:
        return {
            "traces": _serialize_traces(limit=limit_traces, trace_id_filter=trace_id),
            "logs": log_ring.recent(limit=limit_logs, trace_id=trace_id, event_type=event_type),
            "memory": {
                "preferences": runner.session_store.get_preferences(user_id),
                "notes_count": len(runner.session_store.get_memory_notes(user_id, limit=100)),
                "active_messages": len(runner.session_store.get_messages(session_id, include_compacted=False)),
                "total_messages": len(runner.session_store.get_messages(session_id, include_compacted=True)),
                "has_summary": bool(runner.session_store.get_summary(session_id)),
                "summary": runner.session_store.get_summary(session_id),
            },
        }

    @app.post("/api/chat")
    async def chat(req: ChatRequest) -> dict[str, Any]:
        pii_in = contains_pii(req.message)
        t0 = time.perf_counter()
        reply = await runner.run_turn(req.message, user_id=req.user_id, session_id=req.session_id)
        await runner.flush_memory(timeout=5.0)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "reply": reply,
            "duration_ms": elapsed_ms,
            "pii_redacted_input": pii_in,
            "pending_actions": [
                _serialize_hitl_action(a) for a in reversed(get_hitl_gate().list_actions(status="pending"))
            ],
        }

    @app.post("/api/chat/stream")
    async def chat_stream(req: ChatRequest) -> StreamingResponse:
        """Stream live agent-routing and tool-call progress over Server-Sent Events."""

        def sse(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data, default=str, ensure_ascii=False)}\n\n"

        async def generator() -> AsyncIterator[str]:
            pii_in = contains_pii(req.message)
            t0 = time.perf_counter()
            agents_visited: list[str] = []
            tools_called: list[str] = []
            trace_id_hex: str | None = None
            final_author: str | None = None
            final_chunks: list[str] = []

            yield sse("status", {"step": "received", "label": "Routing through War Room Coordinator…", "pii_redacted_input": pii_in})

            try:
                with query_span(req.message, session_id=req.session_id, user_id=req.user_id) as q_span:
                    q_ctx = q_span.get_span_context()
                    if q_ctx and q_ctx.is_valid:
                        trace_id_hex = f"{q_ctx.trace_id:032x}"

                    async with _logger.aoperation(
                        "run_turn",
                        actor="war_room_ui",
                        inputs={"query_preview": req.message[:200], "user_id": req.user_id},
                        session_id=req.session_id,
                    ) as op:
                        control = runner._handle_control_command(
                            req.message, user_id=req.user_id, session_id=req.session_id
                        )
                        if control is not None:
                            op.outputs = {"handled_by": "human_control_command"}
                            reply = redact_text(control)
                            final_author = "human_control"
                        elif not _has_llm_credentials():
                            op.status = "error"
                            op.error_message = "Missing LLM credentials."
                            op.recovery_hint = "Configure Secret Manager (USE_SECRET_MANAGER=true + GOOGLE_CLOUD_PROJECT) or GOOGLE_API_KEY."
                            reply = (
                                "**LLM credentials are not configured.** Set `GOOGLE_CLOUD_PROJECT` "
                                "with `USE_SECRET_MANAGER=true` (recommended) or export `GOOGLE_API_KEY`, "
                                "then restart `war-room-ui`. All deterministic dashboard views, trade "
                                "calculations, lineup optimizer, and HITL controls still work offline."
                            )
                            final_author = "system"
                        else:
                            if runner._tracing_plugin is not None:
                                runner._tracing_plugin.bind_query_span(req.session_id, q_span)
                            try:
                                content = types.Content(role="user", parts=[types.Part(text=req.message)])
                                async for event in runner.runner.run_async(
                                    user_id=req.user_id,
                                    session_id=req.session_id,
                                    new_message=content,
                                ):
                                    author = getattr(event, "author", None)
                                    if author and author != "user" and (not agents_visited or agents_visited[-1] != author):
                                        agents_visited.append(author)
                                        model_id = _AGENT_MODELS.get(author, "")
                                        yield sse(
                                            "status",
                                            {
                                                "step": "agent",
                                                "agent": author,
                                                "model": model_id,
                                                "label": f"{author}" + (f" · {model_id}" if model_id else ""),
                                            },
                                        )

                                    for fc in event.get_function_calls() or []:
                                        fname = fc.name or "tool"
                                        if fname == "transfer_to_agent":
                                            target = (fc.args or {}).get("agent_name", "specialist")
                                            yield sse(
                                                "status",
                                                {
                                                    "step": "transfer",
                                                    "agent": target,
                                                    "model": _AGENT_MODELS.get(target, ""),
                                                    "label": f"Delegating → {target}",
                                                },
                                            )
                                        else:
                                            tools_called.append(fname)
                                            yield sse(
                                                "status",
                                                {
                                                    "step": "tool_call",
                                                    "tool": fname,
                                                    "label": f"Calling {fname}()…",
                                                },
                                            )

                                    for fr in event.get_function_responses() or []:
                                        fname = fr.name or "tool"
                                        if fname == "transfer_to_agent":
                                            continue
                                        resp = fr.response if isinstance(fr.response, dict) else {}
                                        badge = resp.get("verdict") or resp.get("status") or "done"
                                        yield sse(
                                            "status",
                                            {
                                                "step": "tool_result",
                                                "tool": fname,
                                                "status": str(badge),
                                                "label": f"{fname} → {badge}",
                                            },
                                        )

                                    if event.is_final_response() and event.content and event.content.parts:
                                        texts = [p.text for p in event.content.parts if getattr(p, "text", None)]
                                        if texts:
                                            final_chunks = texts
                                            final_author = author
                            finally:
                                if runner._tracing_plugin is not None:
                                    runner._tracing_plugin.unbind_query_span(req.session_id)

                            reply = redact_text("".join(final_chunks).strip()) or "(No text response returned.)"
                            op.outputs = {"final_author": final_author, "reply_length": len(reply)}

                await runner.flush_memory(timeout=5.0)
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                yield sse(
                    "done",
                    {
                        "reply": reply,
                        "final_author": final_author or "war_room_coordinator",
                        "model_used": _AGENT_MODELS.get(final_author or "", ""),
                        "agents_visited": agents_visited,
                        "tools_called": tools_called,
                        "trace_id": trace_id_hex,
                        "duration_ms": elapsed_ms,
                        "pii_redacted_input": pii_in,
                        "pending_actions": [
                            _serialize_hitl_action(a)
                            for a in reversed(get_hitl_gate().list_actions(status="pending"))
                        ],
                    },
                )
            except Exception as exc:
                msg = redact_text(f"{type(exc).__name__}: {exc}")
                yield sse("error", {"error": msg, "trace_id": trace_id_hex})

        return StreamingResponse(
            generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for ``war-room-ui`` / ``python -m web.server``."""
    parser = argparse.ArgumentParser(description="Launch the Fantasy Football War Room web UI.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("PORT", "8088")),
        help="Bind port (default: PORT env var or 8088).",
    )
    parser.add_argument("--in-memory", action="store_true", help="Use ephemeral in-memory session/memory stores.")
    parser.add_argument("--log-level", default="info", help="Uvicorn log level (default: info).")
    args = parser.parse_args(argv)

    app = create_app(in_memory=args.in_memory)
    print(f"\n  Fantasy Football War Room UI → http://{args.host}:{args.port}\n")
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())


if __name__ == "__main__":
    main()
