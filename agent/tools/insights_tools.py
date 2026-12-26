"""Read-only matchup strength (DvP), scoring trends, SOS, and news wire tool.

Backed by the companion synthetic dataset ``data/mock_insights.json`` so the
ADK agents and the War Room web UI share one consistent source of truth without
altering the core ``data/mock_league.json`` / ``mock_injuries.json`` /
``mock_waiver_pool.json`` fixtures.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Literal

from google.adk.tools.tool_context import ToolContext
from pydantic import Field, ValidationError

from agent.observability.logger import get_logger
from agent.observability.tracing import set_span_attributes, tool_span
from agent.tools.providers import DEFAULT_DATA_DIR, get_provider
from agent.tools.schemas import (
    StrictModel,
    make_error_response,
    validation_error_response,
)

_logger = get_logger("tools.insights")

NewsTag = Literal["INJURY", "WAIVER", "WEATHER", "ROLE_CHANGE", "TRADE_BUZZ", "BYE"]
INSIGHTS_FILENAME = "mock_insights.json"


class GetMatchupAndNewsInput(StrictModel):
    """Input schema for ``get_matchup_and_news``."""

    player_ids: list[str] | None = Field(default=None, max_length=25)
    news_tag: NewsTag | None = None
    include_slate: bool = True
    include_news: bool = True
    include_fantasy_matchup: bool = True
    news_limit: int = Field(default=8, ge=1, le=25)


class PlayerMatchupInsight(StrictModel):
    """Enriched Week 9 matchup, scoring range, and SOS snapshot for one player."""

    player_id: str
    name: str
    position: str
    nfl_team: str
    owner_team_id: str | None = None
    opponent: str | None = None
    is_home: bool | None = None
    is_bye: bool = False
    dvp_rank: int | None = None
    dvp_grade: str | None = None
    dvp_pts_allowed_avg: float | None = None
    projected_points_week: float = 0.0
    floor_week: float = 0.0
    ceiling_week: float = 0.0
    season_avg_ppg: float = 0.0
    recent_scores: list[dict[str, Any]] = Field(default_factory=list)
    ros_sos_avg: float | None = None
    ros_sos_grade: str | None = None
    playoff_sos_avg: float | None = None
    playoff_sos_grade: str | None = None
    sos_tag: str | None = None
    value_trend_30d: int = 0
    usage: dict[str, Any] = Field(default_factory=dict)


class GetMatchupAndNewsOutput(StrictModel):
    """Output schema for ``get_matchup_and_news``."""

    status: Literal["ok"] = "ok"
    data_mode: str
    is_synthetic: bool
    season: int
    week: int
    dvp_scale_note: str
    player_insights: list[PlayerMatchupInsight] = Field(default_factory=list)
    week9_slate: list[dict[str, Any]] = Field(default_factory=list)
    fantasy_matchup: dict[str, Any] | None = None
    news: list[dict[str, Any]] = Field(default_factory=list)
    note: str | None = None


@functools.lru_cache(maxsize=2)
def load_mock_insights(data_dir: str | None = None) -> dict[str, Any]:
    """Load and cache ``data/mock_insights.json`` (returns empty dict if missing)."""
    base = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
    path = base / INSIGHTS_FILENAME
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def get_week9_matchup_for(
    insights: dict[str, Any],
    nfl_team: str,
    position: str,
    *,
    week: int = 9,
) -> dict[str, Any]:
    """Resolve opponent and Defense-vs-Position (DvP) details for ``nfl_team`` in ``week``."""
    sched = insights.get("team_schedule", {}).get(nfl_team, {}).get(str(week))
    if not sched:
        return {"opponent": None, "home": None, "is_bye": False, "label": "—", "dvp": None}
    if sched.get("is_bye") or not sched.get("opponent"):
        return {"opponent": None, "home": None, "is_bye": True, "label": "BYE", "dvp": None}
    opp = sched["opponent"]
    home = bool(sched.get("home"))
    dvp = insights.get("franchises", {}).get(opp, {}).get("dvp", {}).get(position)
    return {
        "opponent": opp,
        "home": home,
        "is_bye": False,
        "label": f"vs {opp}" if home else f"@ {opp}",
        "game_id": sched.get("game_id"),
        "dvp": dvp,
    }


def get_matchup_and_news(
    player_ids: list[str] | None = None,
    news_tag: str | None = None,
    include_slate: bool = True,
    include_news: bool = True,
    include_fantasy_matchup: bool = True,
    news_limit: int = 8,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Fetch Week 9 matchup strength (DvP), floor/ceiling, SOS, slate, and news wire.

    Use this read-only tool to inspect Defense-vs-Position matchup grades (1 =
    toughest defense, 16 = easiest), projected floor/ceiling ranges, recent
    Weeks 1-8 scoring, rest-of-season and playoff (Weeks 15-17) strength of
    schedule, game spreads/totals, the user's Week 9 head-to-head fantasy
    matchup, and synthetic beat-writer news blurbs.

    Args:
        player_ids: Optional list of player IDs (e.g., ``["p_0102", "p_9004"]``)
            to return detailed matchup, usage, recent-score, and SOS snapshots for.
        news_tag: Optional news filter: ``INJURY``, ``WAIVER``, ``WEATHER``,
            ``ROLE_CHANGE``, ``TRADE_BUZZ``, or ``BYE``.
        include_slate: Whether to include the Week 9 game slate (kickoff, spread, O/U).
        include_news: Whether to include recent news-wire items.
        include_fantasy_matchup: Whether to include the user team's Week 9 H2H matchup.
        news_limit: Maximum number of news items to return (1-25).
    """
    actor = getattr(tool_context, "agent_name", None) or "scout_agent"
    session = getattr(tool_context, "session", None) if tool_context is not None else None
    session_id = getattr(session, "id", None)
    raw_inputs = {
        "player_ids": player_ids,
        "news_tag": news_tag,
        "include_slate": include_slate,
        "include_news": include_news,
        "include_fantasy_matchup": include_fantasy_matchup,
        "news_limit": news_limit,
    }

    with tool_span("get_matchup_and_news", actor=actor, inputs=raw_inputs) as span:
        with _logger.operation(
            "get_matchup_and_news",
            actor=actor,
            inputs=raw_inputs,
            session_id=session_id,
        ) as op:
            try:
                req = GetMatchupAndNewsInput.model_validate(raw_inputs)
            except ValidationError as exc:
                err = validation_error_response(exc, tool_name="get_matchup_and_news")
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                set_span_attributes(span, {"war_room.tool.status": "error"})
                return err

            provider = get_provider()
            league = provider.get_league()
            if not provider.is_synthetic:
                out = GetMatchupAndNewsOutput(
                    data_mode=provider.mode,
                    is_synthetic=False,
                    season=league.season,
                    week=league.current_week,
                    dvp_scale_note="Synthetic DvP/news insights are only available in DATA_MODE=mock.",
                    note="Live Sleeper mode is active; synthetic mock_insights.json is omitted to avoid mixing fictional stats with real players.",
                )
                op.outputs = {"player_count": 0, "news_count": 0, "skipped_live_mode": True}
                return out.model_dump(mode="json")

            insights = load_mock_insights()
            if not insights:
                err = make_error_response(
                    "INSIGHTS_UNAVAILABLE",
                    "Synthetic insights dataset (data/mock_insights.json) was not found.",
                    "Rely on `get_league_roster`, `get_waiver_pool`, and `fetch_synthetic_injury_report` instead.",
                )
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                return err

            player_items: list[PlayerMatchupInsight] = []
            missing: list[str] = []
            for pid in req.player_ids or []:
                player, owner_id = provider.find_player(pid)
                if player is None:
                    missing.append(pid)
                    continue
                p_ins = insights.get("players", {}).get(pid, {})
                m = get_week9_matchup_for(insights, player.nfl_team, player.position, week=league.current_week)
                dvp = m.get("dvp") or {}
                player_items.append(
                    PlayerMatchupInsight(
                        player_id=player.player_id,
                        name=player.name,
                        position=player.position,
                        nfl_team=player.nfl_team,
                        owner_team_id=owner_id,
                        opponent=m.get("opponent"),
                        is_home=m.get("home"),
                        is_bye=bool(m.get("is_bye")),
                        dvp_rank=dvp.get("rank"),
                        dvp_grade=dvp.get("grade"),
                        dvp_pts_allowed_avg=dvp.get("pts_allowed_avg"),
                        projected_points_week=player.projected_points_week,
                        floor_week=float(p_ins.get("floor_week", 0.0)),
                        ceiling_week=float(p_ins.get("ceiling_week", 0.0)),
                        season_avg_ppg=player.season_avg_ppg,
                        recent_scores=list(p_ins.get("weekly_scores", []))[-4:],
                        ros_sos_avg=p_ins.get("ros_sos_avg"),
                        ros_sos_grade=p_ins.get("ros_sos_grade"),
                        playoff_sos_avg=p_ins.get("playoff_sos_avg"),
                        playoff_sos_grade=p_ins.get("playoff_sos_grade"),
                        sos_tag=p_ins.get("sos_tag"),
                        value_trend_30d=int(p_ins.get("value_trend_30d", 0)),
                        usage=dict(p_ins.get("usage", {})),
                    )
                )

            if missing:
                err = make_error_response(
                    "PLAYER_NOT_FOUND",
                    f"Unknown player ID(s): {', '.join(missing)}.",
                    "Call `get_league_roster` or `get_waiver_pool` to look up valid player IDs and retry.",
                    details={"missing_player_ids": missing},
                )
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                set_span_attributes(span, {"war_room.tool.status": "error"})
                return err

            news_items: list[dict[str, Any]] = []
            if req.include_news:
                raw_news = list(insights.get("news", []))
                if req.news_tag:
                    raw_news = [n for n in raw_news if n.get("tag") == req.news_tag]
                if req.player_ids:
                    wanted = set(req.player_ids)
                    matched = [n for n in raw_news if wanted & set(n.get("player_ids", []))]
                    if matched:
                        raw_news = matched
                news_items = raw_news[: req.news_limit]

            fantasy_matchup: dict[str, Any] | None = None
            if req.include_fantasy_matchup:
                uid = league.user_team_id
                fm = next(
                    (
                        x
                        for x in insights.get("fantasy_matchups_week9", [])
                        if x.get("home_team_id") == uid or x.get("away_team_id") == uid
                    ),
                    None,
                )
                if fm:
                    opp_id = fm["away_team_id"] if fm["home_team_id"] == uid else fm["home_team_id"]
                    u_team = provider.get_team_roster(uid)
                    o_team = provider.get_team_roster(opp_id)
                    u_proj = round(
                        sum(p.projected_points_week for p in (u_team.players if u_team else []) if p.roster_slot not in {"BN", "IR"}),
                        1,
                    )
                    o_proj = round(
                        sum(p.projected_points_week for p in (o_team.players if o_team else []) if p.roster_slot not in {"BN", "IR"}),
                        1,
                    )
                    fantasy_matchup = {
                        **fm,
                        "user_team_id": uid,
                        "user_projected": u_proj,
                        "opponent_team_id": opp_id,
                        "opponent_team_name": o_team.team_name if o_team else opp_id,
                        "opponent_record": o_team.record if o_team else "",
                        "opponent_projected": o_proj,
                    }

            out = GetMatchupAndNewsOutput(
                data_mode=provider.mode,
                is_synthetic=True,
                season=int(insights.get("season", league.season)),
                week=int(insights.get("week", league.current_week)),
                dvp_scale_note=str(insights.get("dvp_scale_note", "")),
                player_insights=player_items,
                week9_slate=list(insights.get("week9_games", [])) if req.include_slate else [],
                fantasy_matchup=fantasy_matchup,
                news=news_items,
            )
            op.outputs = {
                "player_count": len(player_items),
                "news_count": len(news_items),
                "slate_count": len(out.week9_slate),
            }
            set_span_attributes(span, {"war_room.tool.status": "ok", "war_room.insights.players": len(player_items)})
            return out.model_dump(mode="json")
