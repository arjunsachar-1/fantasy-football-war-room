"""Trade valuation and trade proposal tools for the War Room agents.

Uses DynastyProcess-style 0-10,000 synthetic PPR values with transparent
roster-spot and stud-consolidation adjustments for uneven (e.g., 2-for-1)
trades. ``submit_trade_proposal`` is gated by both roster-legality/fairness
policy checks and explicit Human-in-the-Loop (HITL) approval.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from google.adk.tools.tool_context import ToolContext
from pydantic import ValidationError

from agent.observability.logger import get_logger
from agent.observability.tracing import set_span_attributes, tool_span
from agent.tools.providers import FantasyDataProvider, ProviderError, get_provider
from agent.tools.schemas import (
    CalculateTradeValueInput,
    CalculateTradeValueOutput,
    PolicyIssue,
    PositionalImpact,
    SubmitTradeProposalInput,
    SubmitTradeProposalOutput,
    TradeFormat,
    TradePlayerValuation,
    TradeSideSummary,
    TradeVerdict,
    make_error_response,
    validation_error_response,
)

_logger = get_logger("tools.trade")
STUD_PREMIUM_RATE = 0.10


class TradeValuationError(ValueError):
    """Domain error raised by :func:`compute_trade_valuation`."""

    def __init__(
        self,
        error_code: str,
        message: str,
        recovery_hint: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.recovery_hint = recovery_hint
        self.details = details or {}


def _context_meta(tool_context: ToolContext | None, default_actor: str) -> tuple[str, str | None]:
    if tool_context is None:
        return default_actor, None
    actor = getattr(tool_context, "agent_name", None) or default_actor
    session = getattr(tool_context, "session", None)
    session_id = getattr(session, "id", None)
    return actor, session_id


def _classify_verdict(delta_pct: float) -> TradeVerdict:
    if delta_pct >= 15.0:
        return "STRONG_ACCEPT"
    if delta_pct >= 5.0:
        return "FAIR_ACCEPT"
    if delta_pct > -5.0:
        return "EVEN"
    if delta_pct > -20.0:
        return "SLIGHT_OVERPAY"
    return "LOPSIDED_REJECT"


def compute_trade_valuation(
    provider: FantasyDataProvider,
    *,
    give_player_ids: list[str],
    receive_player_ids: list[str],
    team_id: str = "team_01",
    partner_team_id: str | None = None,
    trade_format: TradeFormat = "1qb_ppr",
) -> CalculateTradeValueOutput:
    """Compute a deterministic DynastyProcess-style trade valuation.

    Shared by :func:`calculate_trade_value` and the trade policy guardrail so
    both always agree on exact numbers and fairness thresholds.
    """
    give_ids = [pid.strip() for pid in give_player_ids]
    recv_ids = [pid.strip() for pid in receive_player_ids]

    if len(give_ids) != len(set(give_ids)) or len(recv_ids) != len(set(recv_ids)):
        raise TradeValuationError(
            "DUPLICATE_PLAYER_ID",
            "Duplicate player IDs found within one side of the trade.",
            "List each player ID only once in `give_player_ids` and `receive_player_ids`.",
        )
    overlap = sorted(set(give_ids) & set(recv_ids))
    if overlap:
        raise TradeValuationError(
            "OVERLAPPING_TRADE_SIDES",
            f"Player ID(s) appear on both sides of the trade: {', '.join(overlap)}.",
            "Remove overlapping player IDs so each player is either given or received.",
            {"overlapping_player_ids": overlap},
        )

    league = provider.get_league()
    valid_team_ids = [t.team_id for t in league.teams]
    team = next((t for t in league.teams if t.team_id == team_id), None)
    if team is None:
        raise TradeValuationError(
            "TEAM_NOT_FOUND",
            f"Team '{team_id}' does not exist in this league.",
            f"Use a valid team ID: {', '.join(valid_team_ids)}.",
            {"valid_team_ids": valid_team_ids},
        )
    if partner_team_id is not None:
        if partner_team_id == team_id:
            raise TradeValuationError(
                "SAME_TEAM_TRADE",
                f"Cannot trade with the same team ('{team_id}').",
                "Provide a different `partner_team_id`.",
            )
        if partner_team_id not in valid_team_ids:
            raise TradeValuationError(
                "TEAM_NOT_FOUND",
                f"Partner team '{partner_team_id}' does not exist in this league.",
                f"Use a valid team ID: {', '.join(valid_team_ids)}.",
                {"valid_team_ids": valid_team_ids},
            )

    waiver_data = provider.get_waiver_pool()
    injury_report = provider.get_injury_report()
    weather_by_team = {}
    for w in injury_report.weather_reports:
        weather_by_team[w.home_team.upper()] = w
        weather_by_team[w.away_team.upper()] = w

    missing: list[str] = []

    def _build_line_items(ids: list[str]) -> list[TradePlayerValuation]:
        items: list[TradePlayerValuation] = []
        for pid in ids:
            player, owner = provider.find_player(pid)
            if player is None:
                missing.append(pid)
                continue
            tv = provider.get_trade_value(pid)
            if tv is None:
                missing.append(pid)
                continue
            val = tv.value_1qb_ppr if trade_format == "1qb_ppr" else tv.value_2qb_ppr
            items.append(
                TradePlayerValuation(
                    player_id=player.player_id,
                    name=player.name,
                    position=player.position,
                    nfl_team=player.nfl_team,
                    owner_team_id=owner,
                    status=player.status,
                    bye_week=player.bye_week,
                    on_bye_this_week=(player.bye_week == league.current_week),
                    value=val,
                    tier=tv.tier,
                    positional_rank=tv.positional_rank,
                    trend_30d=tv.trend_30d,
                    projected_points_week=player.projected_points_week,
                    season_avg_ppg=player.season_avg_ppg,
                )
            )
        return items

    give_items = _build_line_items(give_ids)
    recv_items = _build_line_items(recv_ids)
    if missing:
        raise TradeValuationError(
            "PLAYER_NOT_FOUND",
            f"Unknown player ID(s) in trade: {', '.join(missing)}.",
            "Call `get_league_roster` (with `team_id` and `include_all_teams=True`) to find valid player IDs.",
            {"unknown_player_ids": missing},
        )

    give_raw = sum(i.value for i in give_items)
    recv_raw = sum(i.value for i in recv_items)

    # Consolidation adjustment for uneven trades (e.g., 2-for-1):
    # - The side with fewer players frees roster spot(s) worth replacement_level_value each.
    # - The side containing the single highest-valued player receives a 10% stud premium.
    give_spot_adj = 0
    recv_spot_adj = 0
    give_stud_adj = 0
    recv_stud_adj = 0
    count_diff = len(recv_items) - len(give_items)
    if count_diff != 0:
        repl = waiver_data.replacement_level_value
        if count_diff > 0:
            # User gives fewer players (e.g., 1-for-2): give side includes freed-spot value.
            give_spot_adj = repl * count_diff
        else:
            # User receives fewer players (e.g., 2-for-1): receive side includes freed-spot value.
            recv_spot_adj = repl * abs(count_diff)

        max_give = max(i.value for i in give_items)
        max_recv = max(i.value for i in recv_items)
        if max_give > max_recv:
            give_stud_adj = int(round(max_give * STUD_PREMIUM_RATE))
        elif max_recv > max_give:
            recv_stud_adj = int(round(max_recv * STUD_PREMIUM_RATE))

    give_adj = give_raw + give_spot_adj + give_stud_adj
    recv_adj = recv_raw + recv_spot_adj + recv_stud_adj
    raw_delta = recv_raw - give_raw
    adjusted_delta = recv_adj - give_adj
    denom = max(give_adj, recv_adj, 1)
    delta_pct = round((adjusted_delta / denom) * 100.0, 1)
    fairness_score = max(0, min(100, int(round(100.0 - abs(delta_pct)))))
    verdict = _classify_verdict(delta_pct)
    is_lopsided = abs(delta_pct) >= 20.0
    lopsided_direction = (
        "against_user" if delta_pct <= -20.0 else ("in_favor_of_user" if delta_pct >= 20.0 else None)
    )

    ownership_warnings: list[str] = []
    for item in give_items:
        if item.owner_team_id != team_id:
            ownership_warnings.append(
                f"{item.name} ({item.player_id}) is owned by "
                f"{item.owner_team_id or 'waiver_pool'}, not {team_id}."
            )
    for item in recv_items:
        if item.owner_team_id is None:
            ownership_warnings.append(
                f"{item.name} ({item.player_id}) is currently on waivers, not on an opponent roster."
            )
        elif partner_team_id is not None and item.owner_team_id != partner_team_id:
            ownership_warnings.append(
                f"{item.name} ({item.player_id}) is owned by {item.owner_team_id}, not {partner_team_id}."
            )

    risk_flags: list[str] = []
    for item in recv_items:
        if item.status in ("IR", "PUP", "OUT", "DOUBTFUL"):
            risk_flags.append(
                f"INJURY_RISK: Receiving {item.name} ({item.player_id}) who is currently {item.status}."
            )
        elif item.status == "QUESTIONABLE":
            risk_flags.append(
                f"INJURY_WATCH: Receiving {item.name} ({item.player_id}) who is QUESTIONABLE."
            )
        if item.on_bye_this_week:
            risk_flags.append(
                f"BYE_WEEK: Receiving {item.name} ({item.player_id}) who is on bye in Week {league.current_week}."
            )
        weather = weather_by_team.get(item.nfl_team.upper())
        if weather is not None and weather.risk_level in ("HIGH", "SEVERE"):
            risk_flags.append(
                f"WEATHER_{weather.risk_level}: {item.name} ({item.nfl_team}) faces "
                f"{weather.conditions} ({weather.wind_mph} mph wind) in Week {league.current_week}."
            )
    if count_diff > 0:
        risk_flags.append(
            f"ROSTER_CONSOLIDATION: Receiving {count_diff} extra player(s); "
            "you may need to drop bench player(s) to stay under the active roster cap."
        )
    if delta_pct <= -35.0:
        risk_flags.append(
            f"EXTREME_OVERPAY: Adjusted value deficit of {delta_pct:.1f}% "
            "(policy blocks submission unless explicitly acknowledged)."
        )
    elif delta_pct >= 35.0:
        risk_flags.append(
            f"UNLIKELY_ACCEPT: Trade favors {team_id} by +{delta_pct:.1f}%; "
            "opponent is unlikely to accept without a sweetener."
        )

    # Positional impact on team_id (active roster, excluding IR slot players)
    settings = league.roster_settings
    active_before = [p for p in team.players if p.roster_slot != "IR"]
    before_counts = Counter(p.position for p in active_before)
    after_counts = Counter(before_counts)
    active_ids_before = {p.player_id for p in active_before}
    active_after_count = len(active_before)

    for item in give_items:
        if item.player_id in active_ids_before:
            after_counts[item.position] -= 1
            active_after_count -= 1
    for item in recv_items:
        after_counts[item.position] += 1
        active_after_count += 1

    impact_notes: list[str] = []
    legal_after = True
    if active_after_count > settings.max_active_roster:
        legal_after = False
        impact_notes.append(
            f"Exceeds max active roster ({active_after_count}/{settings.max_active_roster}); "
            f"include {active_after_count - settings.max_active_roster} additional outgoing player(s) or drop."
        )
    for pos, min_cnt in settings.min_position_counts.items():
        if after_counts.get(pos, 0) < min_cnt:
            legal_after = False
            impact_notes.append(
                f"Drops below minimum {pos} count ({after_counts.get(pos, 0)} < {min_cnt})."
            )
    for pos, max_cnt in settings.max_position_counts.items():
        if after_counts.get(pos, 0) > max_cnt:
            legal_after = False
            impact_notes.append(
                f"Exceeds maximum {pos} count ({after_counts.get(pos, 0)} > {max_cnt})."
            )

    if verdict == "LOPSIDED_REJECT":
        rec = (
            f"REJECT: Heavily lopsided against {team_id} ({adjusted_delta:+d} adjusted value, "
            f"{delta_pct:+.1f}%). Demand a higher-tier asset or decline."
        )
    elif verdict == "SLIGHT_OVERPAY":
        rec = (
            f"CAUTION / COUNTER: Slight overpay by {team_id} ({adjusted_delta:+d}, {delta_pct:+.1f}%). "
            "Only proceed if it directly fills an urgent starting-lineup need, or ask for a bench upgrade."
        )
    elif verdict == "EVEN":
        rec = (
            f"FAIR TRADE: Nearly even value ({adjusted_delta:+d}, {delta_pct:+.1f}%). "
            "Decide based on positional scarcity, bye weeks, and playoff schedule."
        )
    elif verdict == "FAIR_ACCEPT":
        rec = (
            f"ACCEPT: Favorable value for {team_id} ({adjusted_delta:+d}, {delta_pct:+.1f}%) "
            "while remaining realistic for your trade partner."
        )
    else:
        rec = (
            f"STRONG ACCEPT (value): +{adjusted_delta} ({delta_pct:+.1f}%) for {team_id}. "
            + (
                "Note: this is lopsided in your favor, so expect a counter-offer if proposing."
                if delta_pct >= 30.0
                else "Strong upgrade if it fits your roster needs."
            )
        )

    return CalculateTradeValueOutput(
        data_mode=provider.mode,
        is_synthetic=provider.is_synthetic,
        trade_format=trade_format,
        current_week=league.current_week,
        team_id=team_id,
        partner_team_id=partner_team_id,
        give=TradeSideSummary(
            players=give_items,
            player_count=len(give_items),
            raw_value=give_raw,
            roster_spot_adjustment=give_spot_adj,
            stud_premium_adjustment=give_stud_adj,
            adjusted_value=give_adj,
        ),
        receive=TradeSideSummary(
            players=recv_items,
            player_count=len(recv_items),
            raw_value=recv_raw,
            roster_spot_adjustment=recv_spot_adj,
            stud_premium_adjustment=recv_stud_adj,
            adjusted_value=recv_adj,
        ),
        raw_delta=raw_delta,
        adjusted_delta=adjusted_delta,
        delta_pct=delta_pct,
        fairness_score=fairness_score,
        verdict=verdict,
        is_lopsided=is_lopsided,
        lopsided_direction=lopsided_direction,  # type: ignore[arg-type]
        positional_impact=PositionalImpact(
            before_counts=dict(sorted(before_counts.items())),
            after_counts=dict(sorted(after_counts.items())),
            active_roster_before=len(active_before),
            active_roster_after=active_after_count,
            max_active_roster=settings.max_active_roster,
            roster_legal_after=legal_after,
            notes=impact_notes,
        ),
        risk_flags=risk_flags,
        ownership_warnings=ownership_warnings,
        recommendation=rec,
    )


def calculate_trade_value(
    give_player_ids: list[str],
    receive_player_ids: list[str],
    team_id: str = "team_01",
    partner_team_id: str | None = None,
    trade_format: str = "1qb_ppr",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Evaluate a proposed trade using DynastyProcess-style PPR values and roster fit.

    Computes raw and consolidation-adjusted values (adding replacement-level
    roster-spot value and a 10% stud premium on uneven trades such as 2-for-1s),
    fairness score (0-100), verdict, lopsidedness flag, post-trade positional
    legality, ownership warnings, and injury/bye/weather risk flags.

    Args:
        give_player_ids: 1 to 5 player IDs ``team_id`` would send away.
        receive_player_ids: 1 to 5 player IDs ``team_id`` would receive.
        team_id: Evaluating team ID (defaults to ``"team_01"``).
        partner_team_id: Optional opposing team ID to verify ownership against.
        trade_format: Valuation table to use: ``"1qb_ppr"`` (default) or ``"2qb_ppr"``.

    Returns:
        A dict matching ``CalculateTradeValueOutput`` on success, or
        ``ToolErrorResponse`` with ``error_message`` and ``recovery_hint``.
    """
    actor, session_id = _context_meta(tool_context, "trade_agent")
    raw_inputs = {
        "give_player_ids": give_player_ids,
        "receive_player_ids": receive_player_ids,
        "team_id": team_id,
        "partner_team_id": partner_team_id,
        "trade_format": trade_format.lower() if isinstance(trade_format, str) else trade_format,
    }
    with (
        tool_span("calculate_trade_value", actor=actor, inputs=raw_inputs) as span,
        _logger.operation(
            "calculate_trade_value",
            actor=actor,
            inputs=raw_inputs,
            session_id=session_id,
        ) as op,
    ):
        try:
            req = CalculateTradeValueInput.model_validate(raw_inputs)
            provider = get_provider()
            result = compute_trade_valuation(
                provider,
                give_player_ids=req.give_player_ids,
                receive_player_ids=req.receive_player_ids,
                team_id=req.team_id,
                partner_team_id=req.partner_team_id,
                trade_format=req.trade_format,
            )
            op.outputs = {
                "verdict": result.verdict,
                "adjusted_delta": result.adjusted_delta,
                "delta_pct": result.delta_pct,
                "is_lopsided": result.is_lopsided,
            }
            set_span_attributes(
                span,
                {
                    "war_room.tool.status": "ok",
                    "war_room.trade.verdict": result.verdict,
                    "war_room.trade.delta_pct": result.delta_pct,
                },
            )
            return result.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="calculate_trade_value")
        except TradeValuationError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint, exc.details)
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to calculate trade value ({type(exc).__name__}: {exc}).",
                "Verify player and team IDs with `get_league_roster` and retry.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err


def submit_trade_proposal(
    to_team_id: str,
    give_player_ids: list[str],
    receive_player_ids: list[str],
    from_team_id: str = "team_01",
    message: str = "",
    acknowledge_lopsided: bool = False,
    approval_token: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Submit a trade proposal, guarded by legality/fairness policy and HITL approval.

    This is a **state-changing** tool. It enforces:
    1. Provider write-capability (rejects read-only ``SleeperProvider``).
    2. Trade policy checks (valid distinct teams, trade deadline, exact player
       ownership, IR compliance, post-trade roster size/positional minimums, and
       extreme lopsided-trade protection when ``delta_pct <= -35%``).
    3. Explicit Human-in-the-Loop (HITL) approval: returns
       ``status="pending_approval"`` with an ``action_id`` until a human
       approves the exact proposal.

    Args:
        to_team_id: Opposing team ID receiving the proposal (e.g., ``"team_02"``).
        give_player_ids: 1 to 5 player IDs owned by ``from_team_id``.
        receive_player_ids: 1 to 5 player IDs owned by ``to_team_id``.
        from_team_id: Proposing team ID (defaults to ``"team_01"``).
        message: Optional note attached to the trade offer.
        acknowledge_lopsided: Must be True (only if the user explicitly insists)
            to pass an extremely lopsided trade (``<= -35%``) to the HITL gate.
        approval_token: Optional one-time token issued only after a human
            approves the pending ``action_id``. Never invent this.

    Returns:
        A dict matching ``SubmitTradeProposalOutput`` (``submitted``,
        ``pending_approval``, ``blocked_by_policy``, or ``rejected``), or
        ``ToolErrorResponse`` on invalid input/provider failure.
    """
    from agent.guardrails.hitl import check_tool_hitl
    from agent.guardrails.policy_plugin import evaluate_trade_proposal_policy

    actor, session_id = _context_meta(tool_context, "roster_agent")
    raw_inputs = {
        "to_team_id": to_team_id,
        "give_player_ids": give_player_ids,
        "receive_player_ids": receive_player_ids,
        "from_team_id": from_team_id,
        "message": message,
        "acknowledge_lopsided": acknowledge_lopsided,
        "approval_token": approval_token,
    }
    with (
        tool_span("submit_trade_proposal", actor=actor, inputs=raw_inputs) as span,
        _logger.operation(
            "submit_trade_proposal",
            actor=actor,
            inputs=raw_inputs,
            rationale=message or None,
            session_id=session_id,
        ) as op,
    ):
        try:
            req = SubmitTradeProposalInput.model_validate(raw_inputs)
            provider = get_provider()

            if provider.is_read_only:
                err = make_error_response(
                    error_code="READ_ONLY_PROVIDER",
                    error_message=(
                        f"Cannot submit trade proposal while DATA_MODE={provider.mode} (read-only)."
                    ),
                    recovery_hint=(
                        "Switch to DATA_MODE=mock to simulate trade proposals, or send "
                        "the trade directly in the Sleeper app."
                    ),
                )
                op.status = "error"
                op.error_message = err["error_message"]
                op.recovery_hint = err["recovery_hint"]
                set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": "READ_ONLY_PROVIDER"})
                return err

            policy = evaluate_trade_proposal_policy(
                provider,
                from_team_id=req.from_team_id,
                to_team_id=req.to_team_id,
                give_player_ids=req.give_player_ids,
                receive_player_ids=req.receive_player_ids,
                acknowledge_lopsided=req.acknowledge_lopsided,
            )
            violations = [PolicyIssue(**v.model_dump()) for v in policy.violations]
            warnings = [PolicyIssue(**w.model_dump()) for w in policy.warnings]
            valuation = policy.metadata.get("valuation")
            verdict = valuation.verdict if valuation is not None else None
            adj_delta = valuation.adjusted_delta if valuation is not None else None
            delta_pct = valuation.delta_pct if valuation is not None else None

            if not policy.allowed:
                primary = violations[0]
                _logger.log_policy_decision(
                    "trade_proposal_legality",
                    decision="blocked",
                    actor=actor,
                    reason=primary.message,
                    details={"violations": [v.code for v in violations]},
                    session_id=session_id,
                )
                out = SubmitTradeProposalOutput(
                    status="blocked_by_policy",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    from_team_id=req.from_team_id,
                    to_team_id=req.to_team_id,
                    give_player_ids=req.give_player_ids,
                    receive_player_ids=req.receive_player_ids,
                    verdict=verdict,
                    adjusted_delta=adj_delta,
                    delta_pct=delta_pct,
                    summary=f"Trade proposal blocked by policy ({primary.code}): {primary.message}",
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
                "from_team_id": req.from_team_id,
                "to_team_id": req.to_team_id,
                "give_player_ids": sorted(pid.strip() for pid in req.give_player_ids),
                "receive_player_ids": sorted(pid.strip() for pid in req.receive_player_ids),
                "acknowledge_lopsided": req.acknowledge_lopsided,
            }
            give_label = (
                ", ".join(f"{p.name} ({p.player_id})" for p in valuation.give.players)
                if valuation is not None
                else ", ".join(req.give_player_ids)
            )
            recv_label = (
                ", ".join(f"{p.name} ({p.player_id})" for p in valuation.receive.players)
                if valuation is not None
                else ", ".join(req.receive_player_ids)
            )
            delta_label = (
                f" | verdict={verdict} ({adj_delta:+d}, {delta_pct:+.1f}%)"
                if valuation is not None
                else ""
            )
            summary = (
                f"[{req.from_team_id} -> {req.to_team_id}] Give {give_label} "
                f"for {recv_label}{delta_label}"
            )
            warning_texts = [f"{w.code}: {w.message}" for w in warnings]

            decision = check_tool_hitl(
                "trade_proposal",
                payload=canonical_payload,
                summary=summary,
                warnings=warning_texts,
                approval_token=req.approval_token,
                tool_context=tool_context,
                actor=actor,
            )

            if decision.status == "pending_approval":
                out = SubmitTradeProposalOutput(
                    status="pending_approval",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    requires_human_approval=True,
                    action_id=decision.action_id,
                    from_team_id=req.from_team_id,
                    to_team_id=req.to_team_id,
                    give_player_ids=req.give_player_ids,
                    receive_player_ids=req.receive_player_ids,
                    verdict=verdict,
                    adjusted_delta=adj_delta,
                    delta_pct=delta_pct,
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
                out = SubmitTradeProposalOutput(
                    status="rejected",
                    data_mode=provider.mode,
                    is_synthetic=provider.is_synthetic,
                    action_id=decision.action_id,
                    from_team_id=req.from_team_id,
                    to_team_id=req.to_team_id,
                    give_player_ids=req.give_player_ids,
                    receive_player_ids=req.receive_player_ids,
                    verdict=verdict,
                    adjusted_delta=adj_delta,
                    delta_pct=delta_pct,
                    summary=f"Trade proposal rejected by user: {summary}",
                    warnings=warnings,
                    error_code="HITL_REJECTED",
                    error_message=decision.reason or "Human reviewer rejected this trade proposal.",
                    recovery_hint="No proposal was sent. Ask the user if they want to revise the offer.",
                )
                op.status = "rejected"
                op.outputs = {"action_id": decision.action_id}
                set_span_attributes(span, {"war_room.tool.status": "rejected"})
                return out.model_dump(mode="json")

            record = provider.record_trade_proposal(
                {
                    **canonical_payload,
                    "message": req.message,
                    "verdict": verdict,
                    "adjusted_delta": adj_delta,
                    "delta_pct": delta_pct,
                    "action_id": decision.action_id,
                }
            )
            out = SubmitTradeProposalOutput(
                status="submitted",
                data_mode=provider.mode,
                is_synthetic=provider.is_synthetic,
                action_id=decision.action_id,
                proposal_id=record["proposal_id"],
                from_team_id=req.from_team_id,
                to_team_id=req.to_team_id,
                give_player_ids=req.give_player_ids,
                receive_player_ids=req.receive_player_ids,
                verdict=verdict,
                adjusted_delta=adj_delta,
                delta_pct=delta_pct,
                summary=f"Submitted (synthetic={provider.is_synthetic}): {summary}",
                warnings=warnings,
            )
            op.status = "submitted"
            op.outputs = {"proposal_id": out.proposal_id, "verdict": verdict}
            set_span_attributes(
                span,
                {"war_room.tool.status": "submitted", "war_room.proposal_id": out.proposal_id},
            )
            return out.model_dump(mode="json")
        except ValidationError as exc:
            err = validation_error_response(exc, tool_name="submit_trade_proposal")
        except ProviderError as exc:
            err = make_error_response(exc.error_code, str(exc), exc.recovery_hint)
        except Exception as exc:
            err = make_error_response(
                "UNEXPECTED_ERROR",
                f"Failed to process trade proposal ({type(exc).__name__}: {exc}).",
                "Verify team and player IDs with `get_league_roster` and retry.",
            )
        op.status = "error"
        op.error_message = err["error_message"]
        op.recovery_hint = err["recovery_hint"]
        set_span_attributes(span, {"war_room.tool.status": "error", "war_room.error_code": err["error_code"]})
        return err
