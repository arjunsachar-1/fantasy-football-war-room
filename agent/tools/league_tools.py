"""League, waiver-wire, and injury/weather tools for the War Room agents.

Every tool:
- Validates inputs and outputs with strict Pydantic v2 schemas (``extra="forbid"``).
- Emits paired structured JSON intent/outcome logs and an OpenTelemetry span.
- Returns ``error_message`` and ``recovery_hint`` on failure instead of crashing.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from agent.observability.logger import get_logger
from agent.observability.tracing import set_span_attributes, tool_span
from agent.tools.providers import ProviderError, get_provider
from agent.tools.schemas import (
    WEATHER_RISK_ORDER,
    EnrichedWaiverPlayer,
    FetchInjuryReportInput,
    FetchInjuryReportOutput,
    GetLeagueRosterInput,
    GetLeagueRosterOutput,
    GetWaiverPoolInput,
    GetWaiverPoolOutput,
    InjuryReportData,
    LeagueData,
    PolicyIssue,
    RosterAlert,
    SubmitWaiverClaimInput,
    SubmitWaiverClaimOutput,
    TeamRoster,
    TeamSummary,
    WaiverPlayer,
    WeatherReport,
    make_error_response,
    validation_error_response,
)

_logger = get_logger("tools.league")
_STARTER_SLOTS = frozenset({"QB", "RB", "WR", "TE", "FLEX", "K", "DEF"})


def _weather_by_team(report: InjuryReportData) -> dict[str, WeatherReport]:
    mapping: dict[str, WeatherReport] = {}
    for w in report.weather_reports:
        mapping[w.home_team.upper()] = w
        mapping[w.away_team.upper()] = w
    return mapping


def _enrich_waiver_player(
    player: WaiverPlayer,
    *,
    league: LeagueData,
    weather_map: dict[str, WeatherReport],
) -> EnrichedWaiverPlayer:
    on_bye = player.bye_week == league.current_week
    ir_eligible = player.status in league.roster_settings.ir_eligible_statuses
    weather = weather_map.get(player.nfl_team.upper())
    flags: list[str] = []

    if player.status in ("IR", "PUP"):
        flags.append(f"STATUS_{player.status}_CANNOT_PLAY")
    elif player.status in ("OUT", "DOUBTFUL", "QUESTIONABLE"):
        flags.append(f"INJURY_{player.status}")

    if on_bye:
        flags.append(f"ON_BYE_WEEK_{league.current_week}")

    if weather is not None and weather.risk_level in ("HIGH", "SEVERE"):
        flags.append(f"WEATHER_{weather.risk_level}_{weather.wind_mph}MPH")

    weather_summary = (
        f"{weather.risk_level}: {weather.conditions} ({weather.temp_f}F, {weather.wind_mph} mph wind)"
        if weather is not None
        else None
    )
    return EnrichedWaiverPlayer(
        **player.model_dump(),
        on_bye_this_week=on_bye,
        ir_eligible=ir_eligible,
        weather_risk=weather.risk_level if weather is not None else None,
        weather_summary=weather_summary,
        risk_flags=flags,
    )


def _compute_roster_alerts(
    team: TeamRoster,
    *,
    league: LeagueData,
    weather_map: dict[str, WeatherReport],
) -> list[RosterAlert]:
    alerts: list[RosterAlert] = []
    settings = league.roster_settings
    active_players = [p for p in team.players if p.roster_slot != "IR"]
    ir_players = [p for p in team.players if p.roster_slot == "IR"]

    for p in ir_players:
        if p.status not in settings.ir_eligible_statuses:
            alerts.append(
                RosterAlert(
                    severity="CRITICAL",
                    code="INELIGIBLE_PLAYER_IN_IR",
                    player_id=p.player_id,
                    player_name=p.name,
                    message=(
                        f"{p.name} ({p.player_id}) is in an IR slot with status {p.status}. "
                        f"Only {', '.join(settings.ir_eligible_statuses)} players are IR-eligible; "
                        "roster moves are blocked until resolved."
                    ),
                )
            )

    for p in active_players:
        is_starter = p.roster_slot in _STARTER_SLOTS
        if p.bye_week == league.current_week:
            alerts.append(
                RosterAlert(
                    severity="CRITICAL" if is_starter else "INFO",
                    code="STARTER_ON_BYE" if is_starter else "BENCH_ON_BYE",
                    player_id=p.player_id,
                    player_name=p.name,
                    message=(
                        f"{p.name} ({p.player_id}, {p.position}, slot={p.roster_slot}) "
                        f"is on a Week {league.current_week} bye ({p.nfl_team})."
                    ),
                )
            )
        if p.status in ("OUT", "IR", "PUP", "DOUBTFUL"):
            alerts.append(
                RosterAlert(
                    severity="CRITICAL" if is_starter else "WARNING",
                    code=f"{'STARTER' if is_starter else 'BENCH'}_{p.status}",
                    player_id=p.player_id,
                    player_name=p.name,
                    message=(
                        f"{p.name} ({p.player_id}, {p.position}, slot={p.roster_slot}) "
                        f"is designated {p.status} for Week {league.current_week}."
                    ),
                )
            )
        elif p.status == "QUESTIONABLE":
            alerts.append(
                RosterAlert(
                    severity="WARNING",
                    code="PLAYER_QUESTIONABLE",
                    player_id=p.player_id,
                    player_name=p.name,
                    message=(
                        f"{p.name} ({p.player_id}, {p.position}, slot={p.roster_slot}) "
                        "is QUESTIONABLE (not IR-eligible); monitor before kickoff."
                    ),
                )
            )

        weather = weather_map.get(p.nfl_team.upper())
        if weather is not None and weather.risk_level in ("HIGH", "SEVERE"):
            alerts.append(
                RosterAlert(
                    severity="WARNING" if is_starter else "INFO",
                    code=f"WEATHER_{weather.risk_level}",
                    player_id=p.player_id,
                    player_name=p.name,
                    message=(
                        f"{p.name} ({p.nfl_team}) faces {weather.risk_level} weather: "
                        f"{weather.conditions} ({weather.wind_mph} mph wind)."
                    ),
                )
            )

    if len(active_players) >= settings.max_active_roster:
        alerts.append(
            RosterAlert(
                severity="INFO",
                code="ACTIVE_ROSTER_FULL",
                message=(
                    f"Active roster is full ({len(active_players)}/{settings.max_active_roster}). "
                    "Any waiver add to an active/bench slot requires dropping an active player."
                ),
            )
        )
    if len(ir_players) >= settings.ir_slots and settings.ir_slots > 0:
        alerts.append(
            RosterAlert(
                severity="INFO",
                code="IR_SLOT_FULL",
                message=f"IR slots are full ({len(ir_players)}/{settings.ir_slots}).",
            )
        )
    return alerts


def _context_meta(tool_context: ToolContext | None, default_actor: str) -> tuple[str, str | None]:
    if tool_context is None:
        return default_actor, None
    actor = getattr(tool_context, "agent_name", None) or default_actor
    session = getattr(tool_context, "session", None)
    session_id = getattr(session, "id", None)
    return actor, session_id


def get_league_roster(
    team_id: str | None = None,
    include_all_teams: bool = False,
    include_waiver_pool: bool = False,
    position_filter: str | None = None,
    max_waiver_results: int = 15,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Fetch a fantasy team's roster, league settings, FAAB budget, and Week alerts.

    Use this tool to inspect the user's roster (defaults to ``team_01`` / the
    league's ``user_team_id``) or an opponent's roster before scouting waivers,
    evaluating trades, or submitting roster moves. Automatically flags starters
    on bye, injured players, ineligible IR occupants, weather risks, and full
    roster/IR slots.

    Args:
        team_id: Optional team ID (e.g., ``"team_01"``..``"team_10"``). Defaults
            to the user's team when omitted.
        include_all_teams: If True, also returns compact standings and positional
            count summaries for every team in the league.
        include_waiver_pool: If True, includes enriched available waiver players.
        position_filter: Optional position filter (``QB``, ``RB``, ``WR``, ``TE``,
            ``K``, or ``DEF``) applied to the returned waiver pool and roster view.
        max_waiver_results: Maximum waiver players to include when
            ``include_waiver_pool=True`` (1 to 50).

    Returns:
        A dict matching ``GetLeagueRosterOutput`` on success, or
        ``ToolErrorResponse`` containing ``error_message`` and ``recovery_hint``.
    """
    actor, session_id = _context_meta(tool_context, "scout_agent")
    raw_inputs = {
        "team_id": team_id,
        "include_all_teams": include_all_teams,
        "include_waiver_pool": include_waiver_pool,
        "position_filter": position_filter.upper() if isinstance(position_filter, str) else position_filter,
        "max_waiver_results": max_waiver_results,
    }
    with (
        tool_span("get_league_roster", actor=actor, inputs=raw_inputs) as span,
        _logger.operation("get_league_roster", actor=actor, inputs=raw_inputs, session_id=session_id) as op,
    ):
        try:
            req = GetLeagueRosterInput.model_validate(raw_inputs)
            provider = get_provider()
            league = provider.get_league()
            injury_report = provider.get_injury_report()
            weather_map = _weather_by_team(injury_report)

            target_id = req.team_id or league.user_team_id
            team = next((t for t in league.teams if t.team_id == target_id), None)
            if team is None:
                valid_ids = [t.team_id for t in league.teams]
                err = make_error_response(
                    error_code="TEAM_NOT_FOUND",
                    error_message=f"Team '{target_id}' does not exist in this league.",
                    recovery_hint=f"Use one of the valid team IDs: {', '.join(valid_ids)}.",
                    details={"requested_team_id": target_id, "valid_team_ids": valid_ids},
                )
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": "TEAM_NOT_FOUND"})
                return err

            active_players = [p for p in team.players if p.roster_slot != "IR"]
            ir_players = [p for p in team.players if p.roster_slot == "IR"]
            pos_counts = dict(sorted(Counter(p.position for p in active_players).items()))
            alerts = _compute_roster_alerts(team, league=league, weather_map=weather_map)

            displayed_team = team
            if req.position_filter is not None:
                displayed_team = team.model_copy(
                    update={"players": [p for p in team.players if p.position == req.position_filter]}
                )

            summaries: list[TeamSummary] | None = None
            if req.include_all_teams:
                summaries = []
                for t in league.teams:
                    t_active = [p for p in t.players if p.roster_slot != "IR"]
                    t_ir = [p for p in t.players if p.roster_slot == "IR"]
                    summaries.append(
                        TeamSummary(
                            team_id=t.team_id,
                            team_name=t.team_name,
                            manager_handle=t.manager_handle,
                            record=t.record,
                            points_for=t.points_for,
                            faab_remaining=t.faab_remaining,
                            waiver_priority=t.waiver_priority,
                            active_count=len(t_active),
                            ir_count=len(t_ir),
                            position_counts=dict(sorted(Counter(p.position for p in t_active).items())),
                        )
                    )

            waiver_list: list[EnrichedWaiverPlayer] | None = None
            if req.include_waiver_pool:
                pool = provider.get_waiver_pool().waiver_players
                if req.position_filter is not None:
                    pool = [wp for wp in pool if wp.position == req.position_filter]
                pool = sorted(pool, key=lambda wp: (-wp.projected_points_week, -wp.trade_value))
                waiver_list = [
                    _enrich_waiver_player(wp, league=league, weather_map=weather_map)
                    for wp in pool[: req.max_waiver_results]
                ]

            output = GetLeagueRosterOutput(
                data_mode=provider.mode,
                is_synthetic=provider.is_synthetic,
                league_name=league.league_name,
                season=league.season,
                current_week=league.current_week,
                user_team_id=league.user_team_id,
                roster_settings=league.roster_settings,
                team=displayed_team,
                active_roster_count=len(active_players),
                ir_roster_count=len(ir_players),
                position_counts=pos_counts,
                alerts=alerts,
                all_teams_summary=summaries,
                waiver_pool=waiver_list,
            )
            op.outputs = {
                "team_id": team.team_id,
                "active_count": len(active_players),
                "ir_count": len(ir_players),
                "alert_count": len(alerts),
            }
            set_span_attributes(span, {"war_room.tool.status": "ok", "war_room.alert_count": len(alerts)})
            return output.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="get_league_roster")
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to retrieve league roster ({type(exc).__name__}: {exc}).",
                "Retry the request or verify local synthetic files in `data/`.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err


def get_waiver_pool(
    position: str | None = None,
    exclude_bye_week: bool = False,
    exclude_ir_and_out: bool = False,
    sort_by: str = "projected_points_week",
    limit: int = 10,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Browse and filter available waiver-wire players with bye, injury, and weather flags.

    Args:
        position: Optional position filter (``QB``, ``RB``, ``WR``, ``TE``, ``K``, ``DEF``).
        exclude_bye_week: If True, hides players whose team is on bye this week.
        exclude_ir_and_out: If True, hides players designated ``IR``, ``PUP``, or ``OUT``.
        sort_by: Sort metric: ``"projected_points_week"``, ``"trade_value"``,
            or ``"season_avg_ppg"``.
        limit: Maximum number of players to return (1 to 50).

    Returns:
        A dict matching ``GetWaiverPoolOutput`` on success, or
        ``ToolErrorResponse`` with ``error_message`` and ``recovery_hint``.
    """
    actor, session_id = _context_meta(tool_context, "scout_agent")
    raw_inputs = {
        "position": position.upper() if isinstance(position, str) else position,
        "exclude_bye_week": exclude_bye_week,
        "exclude_ir_and_out": exclude_ir_and_out,
        "sort_by": sort_by,
        "limit": limit,
    }
    with (
        tool_span("get_waiver_pool", actor=actor, inputs=raw_inputs) as span,
        _logger.operation("get_waiver_pool", actor=actor, inputs=raw_inputs, session_id=session_id) as op,
    ):
        try:
            req = GetWaiverPoolInput.model_validate(raw_inputs)
            provider = get_provider()
            league = provider.get_league()
            injury_report = provider.get_injury_report()
            weather_map = _weather_by_team(injury_report)
            all_waivers = provider.get_waiver_pool().waiver_players

            filtered = all_waivers
            if req.position is not None:
                filtered = [p for p in filtered if p.position == req.position]
            if req.exclude_bye_week:
                filtered = [p for p in filtered if p.bye_week != league.current_week]
            if req.exclude_ir_and_out:
                filtered = [p for p in filtered if p.status not in ("IR", "PUP", "OUT")]

            filtered = sorted(
                filtered,
                key=lambda p: (-getattr(p, req.sort_by), -p.trade_value, p.player_id),
            )
            enriched = [
                _enrich_waiver_player(p, league=league, weather_map=weather_map)
                for p in filtered[: req.limit]
            ]
            output = GetWaiverPoolOutput(
                data_mode=provider.mode,
                is_synthetic=provider.is_synthetic,
                season=league.season,
                current_week=league.current_week,
                bye_teams=injury_report.bye_teams,
                total_available=len(all_waivers),
                returned_count=len(enriched),
                players=enriched,
            )
            op.outputs = {"returned_count": len(enriched), "total_available": len(all_waivers)}
            set_span_attributes(span, {"war_room.tool.status": "ok", "war_room.returned_count": len(enriched)})
            return output.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="get_waiver_pool")
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to query waiver pool ({type(exc).__name__}: {exc}).",
                "Retry the request or verify `data/mock_waiver_pool.json`.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err


def fetch_synthetic_injury_report(
    player_ids: list[str] | None = None,
    team_code: str | None = None,
    status_filter: str | None = None,
    include_weather: bool = True,
    min_weather_risk: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Fetch weekly injury designations, IR eligibility, bye teams, and weather risks.

    Always call this tool before recommending a waiver pickup, start/sit move,
    or trade involving a questionable/injured player or outdoor matchup.

    Args:
        player_ids: Optional list of player IDs to inspect (e.g., ``["p_0104", "p_9001"]``).
            Valid healthy players are reported under ``healthy_checked_player_ids``;
            unknown IDs return a structured ``PLAYER_NOT_FOUND`` error.
        team_code: Optional pro-franchise code (e.g., ``"GLC"``, ``"SOL"``) to
            filter injuries and weather reports.
        status_filter: Optional injury status (``ACTIVE``, ``QUESTIONABLE``,
            ``DOUBTFUL``, ``OUT``, ``IR``, ``PUP``).
        include_weather: Whether to include Week weather risk reports.
        min_weather_risk: Optional minimum weather risk (``LOW``, ``MODERATE``,
            ``HIGH``, ``SEVERE``).

    Returns:
        A dict matching ``FetchInjuryReportOutput`` on success, or
        ``ToolErrorResponse`` with ``error_message`` and ``recovery_hint``.
    """
    actor, session_id = _context_meta(tool_context, "scout_agent")
    raw_inputs = {
        "player_ids": player_ids,
        "team_code": team_code.upper() if isinstance(team_code, str) else team_code,
        "status_filter": status_filter.upper() if isinstance(status_filter, str) else status_filter,
        "include_weather": include_weather,
        "min_weather_risk": min_weather_risk.upper() if isinstance(min_weather_risk, str) else min_weather_risk,
    }
    with (
        tool_span("fetch_synthetic_injury_report", actor=actor, inputs=raw_inputs) as span,
        _logger.operation(
            "fetch_synthetic_injury_report",
            actor=actor,
            inputs=raw_inputs,
            session_id=session_id,
        ) as op,
    ):
        try:
            req = FetchInjuryReportInput.model_validate(raw_inputs)
            provider = get_provider()
            report = provider.get_injury_report()
            injuries = list(report.injuries)
            healthy_checked: list[str] = []

            if req.player_ids is not None:
                unknown: list[str] = []
                injured_ids = {entry.player_id for entry in injuries}
                for pid in req.player_ids:
                    cleaned = pid.strip()
                    found, _ = provider.find_player(cleaned)
                    if found is None and cleaned not in injured_ids:
                        unknown.append(cleaned)
                    elif cleaned not in injured_ids:
                        healthy_checked.append(cleaned)
                if unknown:
                    err = make_error_response(
                        error_code="PLAYER_NOT_FOUND",
                        error_message=f"Unknown player ID(s): {', '.join(unknown)}.",
                        recovery_hint=(
                            "Call `get_league_roster` or `get_waiver_pool` to look up valid "
                            "player IDs (for example, `p_0104` or `p_9001`) and retry."
                        ),
                        details={"unknown_player_ids": unknown},
                    )
                    op.status = "error"
                    op.error_message = err["error_message"]
                    op.recovery_hint = err["recovery_hint"]
                    set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": "PLAYER_NOT_FOUND"})
                    return err
                wanted = {pid.strip() for pid in req.player_ids}
                injuries = [entry for entry in injuries if entry.player_id in wanted]

            if req.team_code is not None:
                injuries = [e for e in injuries if e.nfl_team.upper() == req.team_code]
            if req.status_filter is not None:
                injuries = [e for e in injuries if e.status == req.status_filter]

            weather: list[WeatherReport] = []
            if req.include_weather:
                weather = list(report.weather_reports)
                if req.team_code is not None:
                    weather = [
                        w
                        for w in weather
                        if req.team_code in (w.home_team.upper(), w.away_team.upper())
                    ]
                if req.min_weather_risk is not None:
                    threshold = WEATHER_RISK_ORDER[req.min_weather_risk]
                    weather = [w for w in weather if WEATHER_RISK_ORDER[w.risk_level] >= threshold]

            note = None
            if provider.mode == "sleeper":
                note = (
                    "Sleeper read-only mode does not bundle synthetic weather or full injury "
                    "notes; switch to DATA_MODE=mock for the full synthetic report."
                )

            output = FetchInjuryReportOutput(
                data_mode=provider.mode,
                is_synthetic=provider.is_synthetic,
                season=report.season,
                week=report.week,
                updated_at=report.updated_at,
                bye_teams=report.bye_teams,
                injuries=injuries,
                healthy_checked_player_ids=healthy_checked,
                weather_reports=weather,
                note=note,
            )
            op.outputs = {
                "injury_count": len(injuries),
                "weather_count": len(weather),
                "healthy_checked_count": len(healthy_checked),
            }
            set_span_attributes(span, {"war_room.tool.status": "ok", "war_room.injury_count": len(injuries)})
            return output.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="fetch_synthetic_injury_report")
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to fetch injury report ({type(exc).__name__}: {exc}).",
                "Retry the request or verify `data/mock_injuries.json`.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err


def submit_waiver_claim(
    add_player_id: str,
    drop_player_id: str | None = None,
    team_id: str = "team_01",
    faab_bid: int = 0,
    target_slot: str = "BN",
    reason: str = "",
    approval_token: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Submit a FAAB waiver claim, guarded by roster-legality policy and HITL approval.

    This is a **state-changing** tool. It enforces:
    1. Provider write-capability (rejects read-only ``SleeperProvider``).
    2. Roster-legality policy checks (player existence/availability, FAAB budget,
       undroppable players, minimum/maximum positional counts, active-roster
       capacity, and IR-slot eligibility/compliance).
    3. Explicit Human-in-the-Loop (HITL) approval: the first unapproved call
       returns ``status="pending_approval"`` with an ``action_id`` and
       ``confirmation_prompt`` without mutating state. Only after a human
       approves that ``action_id`` (or confirms via ADK tool confirmation) will
       the claim be recorded.

    Args:
        add_player_id: Player ID from the waiver pool to add (e.g., ``"p_9004"``).
        drop_player_id: Optional rostered player ID to drop (required when the
            active roster is full and ``target_slot`` is not ``"IR"``).
        team_id: Submitting team ID (defaults to ``"team_01"``).
        faab_bid: FAAB bid amount in dollars (0 up to team's remaining FAAB).
        target_slot: Destination slot: ``"BN"`` (bench, default), ``"ACTIVE"``
            (starting lineup), or ``"IR"`` (requires IR/PUP eligibility and an
            open IR slot).
        reason: Brief strategic rationale for the claim.
        approval_token: Optional one-time token issued only after a human
            explicitly approves the pending ``action_id``. Never invent this.

    Returns:
        A dict matching ``SubmitWaiverClaimOutput`` (``submitted``,
        ``pending_approval``, ``blocked_by_policy``, or ``rejected``), or
        ``ToolErrorResponse`` on invalid input/provider failure.
    """
    from agent.guardrails.hitl import check_tool_hitl
    from agent.guardrails.policy_plugin import evaluate_waiver_claim_policy

    actor, session_id = _context_meta(tool_context, "roster_agent")
    raw_inputs = {
        "add_player_id": add_player_id,
        "drop_player_id": drop_player_id,
        "team_id": team_id,
        "faab_bid": faab_bid,
        "target_slot": target_slot.upper() if isinstance(target_slot, str) else target_slot,
        "reason": reason,
        "approval_token": approval_token,
    }
    with (
        tool_span("submit_waiver_claim", actor=actor, inputs=raw_inputs) as span,
        _logger.operation(
            "submit_waiver_claim",
            actor=actor,
            inputs=raw_inputs,
            rationale=reason or None,
            session_id=session_id,
        ) as op,
    ):
        try:
            req = SubmitWaiverClaimInput.model_validate(raw_inputs)
            provider = get_provider()

            if provider.is_read_only:
                err = make_error_response(
                    error_code="READ_ONLY_PROVIDER",
                    error_message=(
                        f"Cannot submit waiver claim while DATA_MODE={provider.mode} (read-only)."
                    ),
                    recovery_hint=(
                        "Switch to DATA_MODE=mock to simulate waiver claims, or submit "
                        "the claim directly in the Sleeper app."
                    ),
                )
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": "READ_ONLY_PROVIDER"})
                return err

            policy = evaluate_waiver_claim_policy(
                provider,
                team_id=req.team_id,
                add_player_id=req.add_player_id,
                drop_player_id=req.drop_player_id,
                faab_bid=req.faab_bid,
                target_slot=req.target_slot,
            )
            add_player, _ = provider.find_player(req.add_player_id)
            drop_player, _ = (
                provider.find_player(req.drop_player_id) if req.drop_player_id else (None, None)
            )
            add_name = add_player.name if add_player else None
            drop_name = drop_player.name if drop_player else None

            violations = [PolicyIssue(**v.model_dump()) for v in policy.violations]
            warnings = [PolicyIssue(**w.model_dump()) for w in policy.warnings]

            if not policy.allowed:
                primary = violations[0]
                _logger.log_policy_decision(
                    "waiver_claim_legality",
                    decision="blocked",
                    actor=actor,
                    reason=primary.message,
                    details={"violations": [v.code for v in violations]},
                    session_id=session_id,
                )
                out = SubmitWaiverClaimOutput(
                    status="blocked_by_policy",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    team_id=req.team_id,
                    add_player_id=req.add_player_id,
                    add_player_name=add_name,
                    drop_player_id=req.drop_player_id,
                    drop_player_name=drop_name,
                    faab_bid=req.faab_bid,
                    target_slot=req.target_slot,
                    summary=f"Waiver claim blocked by policy ({primary.code}): {primary.message}",
                    violations=violations,
                    warnings=warnings,
                    error_code=primary.code,
                    error_message="; ".join(v.message for v in violations),
                    recovery_hint="; ".join(dict.fromkeys(v.recovery_hint for v in violations)),
                )
                op.status = "blocked_by_policy"
                op.error_message = out.error_message
                op.recovery_hint = out.recovery_hint
                set_span_attributes(span, {"war_room.tool.status": "blocked_by_policy", "war_room.error_code": primary.code})
                return out.model_dump(mode="json")

            canonical_payload = {
                "team_id": req.team_id,
                "add_player_id": req.add_player_id,
                "drop_player_id": req.drop_player_id,
                "faab_bid": req.faab_bid,
                "target_slot": req.target_slot,
            }
            drop_label = (
                f"drop {drop_name} ({req.drop_player_id})"
                if req.drop_player_id
                else "no drop"
            )
            summary = (
                f"[{req.team_id}] Add {add_name} ({req.add_player_id}) to {req.target_slot}, "
                f"{drop_label}, FAAB bid ${req.faab_bid}"
            )
            warning_texts = [f"{w.code}: {w.message}" for w in warnings]

            decision = check_tool_hitl(
                "waiver_claim",
                payload=canonical_payload,
                summary=summary,
                warnings=warning_texts,
                approval_token=req.approval_token,
                tool_context=tool_context,
                actor=actor,
            )

            if decision.status == "pending_approval":
                out = SubmitWaiverClaimOutput(
                    status="pending_approval",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    requires_human_approval=True,
                    action_id=decision.action_id,
                    team_id=req.team_id,
                    add_player_id=req.add_player_id,
                    add_player_name=add_name,
                    drop_player_id=req.drop_player_id,
                    drop_player_name=drop_name,
                    faab_bid=req.faab_bid,
                    target_slot=req.target_slot,
                    summary=f"Awaiting human approval: {summary}",
                    confirmation_prompt=decision.confirmation_prompt,
                    warnings=warnings,
                )
                op.status = "pending_approval"
                op.outputs = {"action_id": decision.action_id}
                set_span_attributes(
                    span,
                    {"war_room.tool.status": "pending_approval", "war_room.hitl.action_id": decision.action_id},
                )
                return out.model_dump(mode="json")

            if decision.status == "rejected":
                out = SubmitWaiverClaimOutput(
                    status="rejected",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    action_id=decision.action_id,
                    team_id=req.team_id,
                    add_player_id=req.add_player_id,
                    add_player_name=add_name,
                    drop_player_id=req.drop_player_id,
                    drop_player_name=drop_name,
                    faab_bid=req.faab_bid,
                    target_slot=req.target_slot,
                    summary=f"Waiver claim rejected by user: {summary}",
                    warnings=warnings,
                    error_code="HITL_REJECTED",
                    error_message=decision.reason or "Human reviewer rejected this waiver claim.",
                    recovery_hint="No changes were made. Ask the user if they want an alternative claim.",
                )
                op.status = "rejected"
                op.outputs = {"action_id": decision.action_id}
                set_span_attributes(span, {"war_room.tool.status": "rejected"})
                return out.model_dump(mode="json")

            record = provider.record_waiver_claim(
                {**canonical_payload, "reason": req.reason, "action_id": decision.action_id}
            )
            out = SubmitWaiverClaimOutput(
                status="submitted",
                data_mode=provider.mode,
                is_synthetic=provider.is_synthetic,
                action_id=decision.action_id,
                claim_id=record["claim_id"],
                team_id=req.team_id,
                add_player_id=req.add_player_id,
                add_player_name=add_name,
                drop_player_id=req.drop_player_id,
                drop_player_name=drop_name,
                faab_bid=req.faab_bid,
                faab_remaining_after=record.get("faab_remaining_after"),
                target_slot=req.target_slot,
                summary=f"Submitted (synthetic={provider.is_synthetic}): {summary}",
                warnings=warnings,
            )
            op.status = "submitted"
            op.outputs = {
                "claim_id": out.claim_id,
                "faab_remaining_after": out.faab_remaining_after,
            }
            set_span_attributes(
                span,
                {"war_room.tool.status": "submitted", "war_room.claim_id": out.claim_id},
            )
            return out.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="submit_waiver_claim")
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to process waiver claim ({type(exc).__name__}: {exc}).",
                "Verify player IDs with `get_league_roster` and `get_waiver_pool`, then retry.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err
