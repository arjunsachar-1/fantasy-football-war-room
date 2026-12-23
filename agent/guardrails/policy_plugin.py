"""Roster-legality policy checks, response self-evaluation, and ADK ``RosterPolicyPlugin``.

Blocks illegal roster mutations (undroppable drops, positional-minimum
violations, IR-slot misuse, starting IR/PUP players, FAAB overbids, roster-cap
overflows, and unacknowledged extremely lopsided trades) *before* they reach
the HITL gate or data provider. Also performs lightweight post-model
self-evaluation and PII scrubbing on outgoing agent responses.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Literal

from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import InvocationContext
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic import Field, ValidationError

from agent.observability.logger import get_logger
from agent.observability.pii_redactor import redact_text
from agent.tools.providers import FantasyDataProvider, ProviderError, get_provider
from agent.tools.schemas import (
    StrictModel,
    SubmitTradeProposalInput,
    SubmitWaiverClaimInput,
    make_error_response,
    validation_error_response,
)
from agent.tools.trade_tools import TradeValuationError, compute_trade_valuation

_logger = get_logger("guardrails.policy")

HIGH_VALUE_DROP_THRESHOLD = 5000
EXTREME_LOPSIDED_BLOCK_PCT = -35.0
LOPSIDED_WARN_PCT = -20.0
UNLIKELY_ACCEPT_WARN_PCT = 35.0

_STATE_CHANGING_TOOLS = frozenset({"submit_waiver_claim", "submit_trade_proposal"})
_FALSE_EXEC_RE = re.compile(
    r"(?i)\b(?:i have|i've|we have|successfully|has been|have been)\s+"
    r"(?:submitted|executed|completed|processed|sent|placed)\s+"
    r"(?:your|the)\s+(?:waiver claim|trade proposal|trade offer|claim|trade)\b"
)
_NEGATION_OR_PENDING_RE = re.compile(
    r"(?i)\b(?:not|not yet|hasn't|haven't|pending|awaiting|approval|blocked|rejected|once you approve|before)\b"
)
_START_REC_RE = re.compile(r"(?i)\b(?:start|plug in|slot in|lock in|fire up)\b")
_CAUTION_RE = re.compile(
    r"(?i)\b(?:do not|don't|cannot|can't|avoid|never|sit|bench|on bye|bye week|on ir|injured reserve|pup|out for|0\.0|ineligible|trap)\b"
)


class PolicyViolation(StrictModel):
    """A single blocking violation or advisory warning produced by a policy rule."""

    code: str
    severity: Literal["BLOCK", "WARN"]
    message: str
    recovery_hint: str


class PolicyResult(StrictModel):
    """Aggregate result of running deterministic policy checks."""

    allowed: bool
    violations: list[PolicyViolation] = Field(default_factory=list)
    warnings: list[PolicyViolation] = Field(default_factory=list)
    checked_rules: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


def _weather_map(provider: FantasyDataProvider) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for w in provider.get_injury_report().weather_reports:
        mapping[w.home_team.upper()] = w
        mapping[w.away_team.upper()] = w
    return mapping


def _check_existing_ir_compliance(
    team_players: list[Any],
    ir_eligible_statuses: list[str],
    *,
    exempt_player_ids: set[str] | None = None,
) -> list[PolicyViolation]:
    exempt = exempt_player_ids or set()
    issues: list[PolicyViolation] = []
    for p in team_players:
        if p.roster_slot == "IR" and p.player_id not in exempt and p.status not in ir_eligible_statuses:
            issues.append(
                PolicyViolation(
                    code="INELIGIBLE_PLAYER_IN_IR",
                    severity="BLOCK",
                    message=(
                        f"{p.name} ({p.player_id}) is occupying an IR slot with status {p.status}. "
                        f"Only {', '.join(ir_eligible_statuses)} players may remain in IR."
                    ),
                    recovery_hint=(
                        f"Activate or drop {p.name} ({p.player_id}) from the IR slot before "
                        "making other roster transactions."
                    ),
                )
            )
    return issues


def evaluate_waiver_claim_policy(
    provider: FantasyDataProvider,
    *,
    team_id: str,
    add_player_id: str,
    drop_player_id: str | None = None,
    faab_bid: int = 0,
    target_slot: str = "BN",
) -> PolicyResult:
    """Validate all roster-legality, IR, FAAB, and risk rules for a waiver claim."""
    violations: list[PolicyViolation] = []
    warnings: list[PolicyViolation] = []
    checked: list[str] = []

    league = provider.get_league()
    settings = league.roster_settings
    slot = target_slot.upper()

    # 1. Team exists
    checked.append("TEAM_EXISTS")
    team = next((t for t in league.teams if t.team_id == team_id), None)
    if team is None:
        valid = ", ".join(t.team_id for t in league.teams)
        violations.append(
            PolicyViolation(
                code="TEAM_NOT_FOUND",
                severity="BLOCK",
                message=f"Team '{team_id}' does not exist in this league.",
                recovery_hint=f"Use a valid team ID: {valid}.",
            )
        )
        return PolicyResult(allowed=False, violations=violations, warnings=warnings, checked_rules=checked)

    # 2. Add player exists and is on waivers
    checked.append("ADD_PLAYER_AVAILABLE")
    add_player, add_owner = provider.find_player(add_player_id)
    if add_player is None:
        violations.append(
            PolicyViolation(
                code="PLAYER_NOT_FOUND",
                severity="BLOCK",
                message=f"Player '{add_player_id}' does not exist in the league or waiver pool.",
                recovery_hint="Call `get_waiver_pool` to list valid available waiver player IDs.",
            )
        )
    elif add_owner is not None:
        violations.append(
            PolicyViolation(
                code="PLAYER_ALREADY_ROSTERED",
                severity="BLOCK",
                message=(
                    f"{add_player.name} ({add_player_id}) is already rostered by '{add_owner}' "
                    "and cannot be claimed off waivers."
                ),
                recovery_hint=(
                    "Pick an unrostered player from `get_waiver_pool`, or propose a trade "
                    f"with '{add_owner}' using `calculate_trade_value` / `submit_trade_proposal`."
                ),
            )
        )

    # 3. No self-swap
    checked.append("NO_SELF_SWAP")
    if drop_player_id is not None and drop_player_id == add_player_id:
        violations.append(
            PolicyViolation(
                code="SELF_SWAP_NOT_ALLOWED",
                severity="BLOCK",
                message=f"Cannot add and drop the same player ('{add_player_id}').",
                recovery_hint="Choose a different `drop_player_id` from your roster.",
            )
        )

    # 4. FAAB budget
    checked.append("FAAB_BUDGET")
    if faab_bid < 0:
        violations.append(
            PolicyViolation(
                code="NEGATIVE_FAAB_BID",
                severity="BLOCK",
                message=f"FAAB bid cannot be negative (${faab_bid}).",
                recovery_hint="Provide a `faab_bid` of 0 or greater.",
            )
        )
    elif faab_bid > team.faab_remaining:
        violations.append(
            PolicyViolation(
                code="INSUFFICIENT_FAAB",
                severity="BLOCK",
                message=(
                    f"FAAB bid of ${faab_bid} exceeds {team.team_name}'s remaining budget "
                    f"of ${team.faab_remaining}."
                ),
                recovery_hint=f"Lower `faab_bid` to ${team.faab_remaining} or less.",
            )
        )
    else:
        if team.faab_remaining > 0 and faab_bid > team.faab_remaining * 0.5:
            warnings.append(
                PolicyViolation(
                    code="HIGH_FAAB_BID",
                    severity="WARN",
                    message=(
                        f"Bid of ${faab_bid} uses over 50% of remaining FAAB (${team.faab_remaining})."
                    ),
                    recovery_hint="Confirm you want to spend aggressively; check suggested FAAB bid.",
                )
            )
        suggested = getattr(add_player, "faab_suggested_bid", None) if add_player else None
        if suggested is not None and suggested > 0 and faab_bid > suggested * 2:
            warnings.append(
                PolicyViolation(
                    code="FAAB_OVERBID_WARNING",
                    severity="WARN",
                    message=f"Bid of ${faab_bid} is more than 2x the suggested bid (${suggested}).",
                    recovery_hint=f"Consider bidding closer to ${suggested}.",
                )
            )

    # 5. Drop player legality
    checked.append("DROP_PLAYER_LEGALITY")
    drop_player = None
    if drop_player_id is not None:
        drop_player = next((p for p in team.players if p.player_id == drop_player_id), None)
        if drop_player is None:
            violations.append(
                PolicyViolation(
                    code="DROP_PLAYER_NOT_ON_ROSTER",
                    severity="BLOCK",
                    message=f"Drop target '{drop_player_id}' is not on {team_id}'s roster.",
                    recovery_hint=f"Call `get_league_roster(team_id='{team_id}')` to pick a valid rostered player.",
                )
            )
        else:
            if drop_player.undroppable:
                violations.append(
                    PolicyViolation(
                        code="UNDROPPABLE_PLAYER",
                        severity="BLOCK",
                        message=(
                            f"{drop_player.name} ({drop_player.player_id}) is on the league "
                            "can't-cut / undroppable list and cannot be dropped."
                        ),
                        recovery_hint="Select a lower-value, droppable bench player (e.g., `undroppable=false`).",
                    )
                )
            elif drop_player.trade_value >= HIGH_VALUE_DROP_THRESHOLD:
                warnings.append(
                    PolicyViolation(
                        code="HIGH_VALUE_DROP_WARNING",
                        severity="WARN",
                        message=(
                            f"{drop_player.name} ({drop_player.player_id}) carries high trade value "
                            f"({drop_player.trade_value}). Consider trading instead of dropping."
                        ),
                        recovery_hint="Drop a lower-value bench player or explore a 2-for-1 trade.",
                    )
                )

    # 6. Existing IR compliance (exempt if dropping the offending IR player)
    checked.append("EXISTING_IR_COMPLIANCE")
    exempt = {drop_player_id} if drop_player_id else set()
    violations.extend(
        _check_existing_ir_compliance(
            team.players,
            list(settings.ir_eligible_statuses),
            exempt_player_ids=exempt,
        )
    )

    active_players = [p for p in team.players if p.roster_slot != "IR"]
    ir_players = [p for p in team.players if p.roster_slot == "IR"]
    dropping_ir = drop_player is not None and drop_player.roster_slot == "IR"
    dropping_active = drop_player is not None and drop_player.roster_slot != "IR"

    # 7. Target slot & IR eligibility / capacity
    checked.append("IR_AND_ROSTER_CAPACITY")
    if slot == "IR":
        if add_player is not None and add_player.status not in settings.ir_eligible_statuses:
            violations.append(
                PolicyViolation(
                    code="ILLEGAL_IR_PLACEMENT",
                    severity="BLOCK",
                    message=(
                        f"Cannot place {add_player.name} ({add_player_id}) directly into IR: "
                        f"status is {add_player.status}, which is not IR-eligible "
                        f"(allowed: {', '.join(settings.ir_eligible_statuses)})."
                    ),
                    recovery_hint="Use `target_slot='BN'` and drop an active bench player instead.",
                )
            )
        ir_after = len(ir_players) - (1 if dropping_ir else 0) + 1
        if ir_after > settings.ir_slots:
            occupants = ", ".join(f"{p.name} ({p.player_id})" for p in ir_players)
            violations.append(
                PolicyViolation(
                    code="IR_SLOT_FULL",
                    severity="BLOCK",
                    message=(
                        f"IR slot capacity exceeded ({ir_after}/{settings.ir_slots}). "
                        f"Currently occupied by: {occupants or 'none'}."
                    ),
                    recovery_hint=(
                        "Drop the current IR occupant to free the IR slot, or add to `target_slot='BN'` "
                        "by dropping an active player."
                    ),
                )
            )
    else:
        if add_player is not None and add_player.status in ("IR", "PUP"):
            if slot == "ACTIVE":
                violations.append(
                    PolicyViolation(
                        code="CANNOT_START_IR_PLAYER",
                        severity="BLOCK",
                        message=(
                            f"Cannot add {add_player.name} ({add_player_id}) to an ACTIVE starting slot: "
                            f"player is on {add_player.status} (0.0 projected points)."
                        ),
                        recovery_hint=(
                            "Choose a healthy active waiver player for your starting lineup, or "
                            "stash on `IR` (if a slot is open) / `BN` only if intentionally holding."
                        ),
                    )
                )
            else:
                warnings.append(
                    PolicyViolation(
                        code="ADDING_IR_PLAYER_TO_BENCH",
                        severity="WARN",
                        message=(
                            f"{add_player.name} ({add_player_id}) is on {add_player.status} "
                            "(0.0 projected points) and cannot play in Week "
                            f"{league.current_week}."
                        ),
                        recovery_hint="Check `fetch_synthetic_injury_report` for return timeline before spending FAAB.",
                    )
                )

        active_after = len(active_players) - (1 if dropping_active else 0) + 1
        if active_after > settings.max_active_roster:
            if dropping_ir:
                violations.append(
                    PolicyViolation(
                        code="IR_DROP_DOES_NOT_FREE_ACTIVE_SLOT",
                        severity="BLOCK",
                        message=(
                            f"Dropping IR player {drop_player.name} ({drop_player.player_id}) does not "  # type: ignore[union-attr]
                            f"free an active roster spot ({len(active_players)}/{settings.max_active_roster} full)."
                        ),
                        recovery_hint="Specify a `drop_player_id` from your active/bench roster (not IR).",
                    )
                )
            else:
                violations.append(
                    PolicyViolation(
                        code="ROSTER_FULL_DROP_REQUIRED",
                        severity="BLOCK",
                        message=(
                            f"Active roster is full ({len(active_players)}/{settings.max_active_roster}); "
                            "adding to an active/bench slot requires dropping an active player."
                        ),
                        recovery_hint="Provide a droppable bench `drop_player_id` from `get_league_roster`.",
                    )
                )

    # 8. Positional minimums & maximums (active roster)
    checked.append("POSITIONAL_LIMITS")
    if add_player is not None and (drop_player_id is None or drop_player is not None):
        counts = Counter(p.position for p in active_players)
        if dropping_active and drop_player is not None:
            counts[drop_player.position] -= 1
        if slot != "IR":
            counts[add_player.position] += 1

        for pos, min_cnt in settings.min_position_counts.items():
            if counts.get(pos, 0) < min_cnt:
                violations.append(
                    PolicyViolation(
                        code="MIN_POSITION_VIOLATION",
                        severity="BLOCK",
                        message=(
                            f"Illegal drop: roster would have {counts.get(pos, 0)} {pos}(s), "
                            f"below the league minimum of {min_cnt}."
                        ),
                        recovery_hint=(
                            f"Drop a player from a deeper position (e.g., WR/RB bench) or add a {pos} instead."
                        ),
                    )
                )
        for pos, max_cnt in settings.max_position_counts.items():
            if counts.get(pos, 0) > max_cnt:
                violations.append(
                    PolicyViolation(
                        code="MAX_POSITION_VIOLATION",
                        severity="BLOCK",
                        message=(
                            f"Roster would have {counts.get(pos, 0)} {pos}(s), "
                            f"exceeding the league maximum of {max_cnt}."
                        ),
                        recovery_hint=f"Drop a {pos} as part of this claim to stay at or below {max_cnt}.",
                    )
                )

    # 9. Bye-week, injury, and weather advisory warnings
    checked.append("WEEKLY_RISK_WARNINGS")
    if add_player is not None:
        if add_player.bye_week == league.current_week:
            warnings.append(
                PolicyViolation(
                    code="ADD_PLAYER_ON_BYE",
                    severity="WARN",
                    message=(
                        f"{add_player.name} ({add_player.nfl_team}) is on bye in Week "
                        f"{league.current_week} and projects for 0.0 points this week."
                    ),
                    recovery_hint="Only claim as a future stash; pick a non-bye player for a Week starter.",
                )
            )
        if add_player.status in ("OUT", "DOUBTFUL", "QUESTIONABLE"):
            if slot == "ACTIVE" and add_player.status == "OUT":
                violations.append(
                    PolicyViolation(
                        code="CANNOT_START_OUT_PLAYER",
                        severity="BLOCK",
                        message=(
                            f"Cannot add {add_player.name} ({add_player_id}) directly to an ACTIVE "
                            f"starting slot while designated OUT for Week {league.current_week}."
                        ),
                        recovery_hint="Select a healthy player to start, or use `target_slot='BN'` to stash.",
                    )
                )
            else:
                warnings.append(
                    PolicyViolation(
                        code=f"ADD_PLAYER_{add_player.status}",
                        severity="WARN",
                        message=(
                            f"{add_player.name} ({add_player_id}) is currently {add_player.status} "
                            f"for Week {league.current_week}."
                        ),
                        recovery_hint="Review `fetch_synthetic_injury_report` before approving.",
                    )
                )
        weather = _weather_map(provider).get(add_player.nfl_team.upper())
        if weather is not None and weather.risk_level in ("HIGH", "SEVERE"):
            warnings.append(
                PolicyViolation(
                    code=f"WEATHER_RISK_{weather.risk_level}",
                    severity="WARN",
                    message=(
                        f"{add_player.name} ({add_player.nfl_team}) faces {weather.risk_level} "
                        f"weather in Week {league.current_week}: {weather.conditions} "
                        f"({weather.wind_mph} mph wind)."
                    ),
                    recovery_hint="Factor weather downgrades into WR/QB/K expectations.",
                )
            )

    return PolicyResult(
        allowed=(len(violations) == 0),
        violations=violations,
        warnings=warnings,
        checked_rules=checked,
    )


def evaluate_trade_proposal_policy(
    provider: FantasyDataProvider,
    *,
    from_team_id: str,
    to_team_id: str,
    give_player_ids: list[str],
    receive_player_ids: list[str],
    acknowledge_lopsided: bool = False,
) -> PolicyResult:
    """Validate ownership, deadline, IR compliance, roster legality, and fairness for a trade."""
    violations: list[PolicyViolation] = []
    warnings: list[PolicyViolation] = []
    checked: list[str] = ["TRADE_VALUATION_AND_IDS"]
    metadata: dict[str, Any] = {}

    league = provider.get_league()
    settings = league.roster_settings

    # 1. Trade deadline
    checked.append("TRADE_DEADLINE")
    if league.current_week > settings.trade_deadline_week:
        violations.append(
            PolicyViolation(
                code="TRADE_DEADLINE_PASSED",
                severity="BLOCK",
                message=(
                    f"The league trade deadline (Week {settings.trade_deadline_week}) has passed "
                    f"(current week: {league.current_week})."
                ),
                recovery_hint="Use the waiver wire (`get_waiver_pool`) instead of proposing trades.",
            )
        )

    # 2. Compute valuation (also validates teams, duplicates, overlap, and player IDs)
    try:
        valuation = compute_trade_valuation(
            provider,
            give_player_ids=give_player_ids,
            receive_player_ids=receive_player_ids,
            team_id=from_team_id,
            partner_team_id=to_team_id,
        )
        metadata["valuation"] = valuation
    except TradeValuationError as exc:
        violations.append(
            PolicyViolation(
                code=exc.error_code,
                severity="BLOCK",
                message=str(exc),
                recovery_hint=exc.recovery_hint,
            )
        )
        return PolicyResult(
            allowed=False,
            violations=violations,
            warnings=warnings,
            checked_rules=checked,
            metadata=metadata,
        )

    # 3. Exact ownership
    checked.append("PLAYER_OWNERSHIP")
    if valuation.ownership_warnings:
        for msg in valuation.ownership_warnings:
            violations.append(
                PolicyViolation(
                    code="INVALID_TRADE_OWNERSHIP",
                    severity="BLOCK",
                    message=msg,
                    recovery_hint=(
                        f"Ensure `give_player_ids` belong to '{from_team_id}' and "
                        f"`receive_player_ids` belong to '{to_team_id}'."
                    ),
                )
            )

    # 4. Existing IR compliance for proposing team
    checked.append("EXISTING_IR_COMPLIANCE")
    from_team = next((t for t in league.teams if t.team_id == from_team_id), None)
    if from_team is not None:
        violations.extend(
            _check_existing_ir_compliance(
                from_team.players,
                list(settings.ir_eligible_statuses),
                exempt_player_ids=set(give_player_ids),
            )
        )

    # 5. Post-trade roster legality
    checked.append("POST_TRADE_ROSTER_LEGALITY")
    if not valuation.positional_impact.roster_legal_after:
        for note in valuation.positional_impact.notes:
            violations.append(
                PolicyViolation(
                    code="POST_TRADE_ROSTER_ILLEGAL",
                    severity="BLOCK",
                    message=f"Post-trade roster for {from_team_id} would be illegal: {note}",
                    recovery_hint="Adjust the trade pieces so active roster size and positional limits remain legal.",
                )
            )

    # 6. Fairness / lopsided-trade guardrail
    checked.append("LOPSIDED_TRADE_CHECK")
    if valuation.delta_pct <= EXTREME_LOPSIDED_BLOCK_PCT and not acknowledge_lopsided:
        violations.append(
            PolicyViolation(
                code="EXTREMELY_LOPSIDED_TRADE",
                severity="BLOCK",
                message=(
                    f"Trade is extremely lopsided against {from_team_id}: "
                    f"adjusted delta {valuation.adjusted_delta:+d} ({valuation.delta_pct:+.1f}%). "
                    "Blocked automatically to protect roster value."
                ),
                recovery_hint=(
                    "Ask for a stronger return or counter-offer. Only set `acknowledge_lopsided=True` "
                    "if the human user explicitly insists on submitting this overpay."
                ),
            )
        )
    elif valuation.delta_pct <= LOPSIDED_WARN_PCT:
        warnings.append(
            PolicyViolation(
                code="LOPSIDED_TRADE_WARNING",
                severity="WARN",
                message=(
                    f"Trade is lopsided against {from_team_id}: "
                    f"adjusted delta {valuation.adjusted_delta:+d} ({valuation.delta_pct:+.1f}%)."
                ),
                recovery_hint="Consider negotiating a fairer counter-offer before approving.",
            )
        )
    elif valuation.delta_pct >= UNLIKELY_ACCEPT_WARN_PCT:
        warnings.append(
            PolicyViolation(
                code="UNLIKELY_PARTNER_ACCEPT",
                severity="WARN",
                message=(
                    f"Trade favors {from_team_id} by {valuation.delta_pct:+.1f}%; "
                    f"{to_team_id} is unlikely to accept as proposed."
                ),
                recovery_hint="Consider adding a depth piece to improve acceptance odds.",
            )
        )

    # 7. Injury / bye / weather warnings
    checked.append("TRADE_RISK_FLAGS")
    for flag in valuation.risk_flags:
        if flag.startswith(("INJURY_RISK:", "BYE_WEEK:", "WEATHER_")):
            warnings.append(
                PolicyViolation(
                    code=flag.split(":", 1)[0],
                    severity="WARN",
                    message=flag,
                    recovery_hint="Review availability and Week matchup before approving.",
                )
            )

    return PolicyResult(
        allowed=(len(violations) == 0),
        violations=violations,
        warnings=warnings,
        checked_rules=checked,
        metadata=metadata,
    )


def self_evaluate_response(
    text: str,
    *,
    executed_actions: list[str] | None = None,
    provider: FantasyDataProvider | None = None,
) -> list[PolicyViolation]:
    """Lightweight deterministic self-eval on an outgoing model response.

    Flags:
    1. Claiming a waiver claim or trade was submitted/executed when no mutation
       actually completed in the current turn.
    2. Recommending starting a player who is currently on IR/PUP or on bye
       without acknowledging their unavailability in the same sentence.
    """
    issues: list[PolicyViolation] = []
    if not text or not text.strip():
        return issues

    executed = executed_actions or []
    if not executed:
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
            if _FALSE_EXEC_RE.search(sentence) and not _NEGATION_OR_PENDING_RE.search(sentence):
                issues.append(
                    PolicyViolation(
                        code="UNVERIFIED_EXECUTION_CLAIM",
                        severity="WARN",
                        message=(
                            "No waiver claim or trade proposal was executed in this turn. "
                            "State-changing actions require explicit human approval."
                        ),
                        recovery_hint="Verify pending approvals before assuming a move completed.",
                    )
                )
                break

    if provider is not None:
        try:
            league = provider.get_league()
            waivers = provider.get_waiver_pool().waiver_players
            unavailable: list[tuple[str, str]] = []
            for t in league.teams:
                for p in t.players:
                    if p.status in ("IR", "PUP"):
                        unavailable.append((p.name, f"status={p.status}"))
                    elif p.bye_week == league.current_week:
                        unavailable.append((p.name, f"Week {league.current_week} BYE"))
            for wp in waivers:
                if wp.status in ("IR", "PUP"):
                    unavailable.append((wp.name, f"status={wp.status}"))
                elif wp.bye_week == league.current_week:
                    unavailable.append((wp.name, f"Week {league.current_week} BYE"))

            for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
                if not _START_REC_RE.search(sentence) or _CAUTION_RE.search(sentence):
                    continue
                for name, reason in unavailable:
                    if name in sentence:
                        issues.append(
                            PolicyViolation(
                                code="UNAVAILABLE_STARTER_MENTION",
                                severity="WARN",
                                message=(
                                    f"Double-check {name}: currently unavailable to start "
                                    f"({reason})."
                                ),
                                recovery_hint="Do not start this player in the current week.",
                            )
                        )
        except Exception:
            # Self-eval must never crash a response.
            pass

    return issues


def _run_tool_policy_check(
    tool_name: str,
    tool_args: dict[str, Any],
    *,
    actor: str,
    session_id: str | None,
) -> dict[str, Any] | None:
    """Shared pre-execution policy check used by both plugin and agent callback."""
    if tool_name not in _STATE_CHANGING_TOOLS:
        return None

    try:
        provider = get_provider()
        if provider.is_read_only:
            return make_error_response(
                "READ_ONLY_PROVIDER",
                f"Cannot run '{tool_name}' while DATA_MODE={provider.mode} (read-only).",
                "Switch to DATA_MODE=mock to simulate roster moves, or submit directly in Sleeper.",
            )

        if tool_name == "submit_waiver_claim":
            normalized = dict(tool_args)
            if isinstance(normalized.get("target_slot"), str):
                normalized["target_slot"] = normalized["target_slot"].upper()
            req = SubmitWaiverClaimInput.model_validate(normalized)
            result = evaluate_waiver_claim_policy(
                provider,
                team_id=req.team_id,
                add_player_id=req.add_player_id,
                drop_player_id=req.drop_player_id,
                faab_bid=req.faab_bid,
                target_slot=req.target_slot,
            )
        else:
            req_t = SubmitTradeProposalInput.model_validate(tool_args)
            result = evaluate_trade_proposal_policy(
                provider,
                from_team_id=req_t.from_team_id,
                to_team_id=req_t.to_team_id,
                give_player_ids=req_t.give_player_ids,
                receive_player_ids=req_t.receive_player_ids,
                acknowledge_lopsided=req_t.acknowledge_lopsided,
            )
    except ValidationError as exc:
        return validation_error_response(exc, tool_name=tool_name)
    except ProviderError as exc:
        return make_error_response(exc.error_code, str(exc), exc.recovery_hint)

    if not result.allowed:
        primary = result.violations[0]
        _logger.log_policy_decision(
            f"pre_tool.{tool_name}",
            decision="blocked",
            actor=actor,
            reason=primary.message,
            details={"violations": [v.code for v in result.violations]},
            session_id=session_id,
        )
        return {
            "status": "blocked_by_policy",
            "data_mode": provider.mode,
            "is_synthetic": provider.is_synthetic,
            "requires_human_approval": False,
            "summary": f"Blocked by RosterPolicyPlugin ({primary.code}): {primary.message}",
            "violations": [v.model_dump(mode="json") for v in result.violations],
            "warnings": [w.model_dump(mode="json") for w in result.warnings],
            "error_code": primary.code,
            "error_message": "; ".join(v.message for v in result.violations),
            "recovery_hint": "; ".join(dict.fromkeys(v.recovery_hint for v in result.violations)),
        }

    return None


def roster_agent_before_tool_guard(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Agent-level ``before_tool_callback`` ensuring ``roster_agent`` is guarded standalone."""
    actor = getattr(tool_context, "agent_name", None) or "roster_agent"
    session = getattr(tool_context, "session", None)
    session_id = getattr(session, "id", None)
    return _run_tool_policy_check(tool.name, args, actor=actor, session_id=session_id)


class RosterPolicyPlugin(BasePlugin):
    """ADK plugin enforcing roster-legality policies, safe tool errors, and self-eval."""

    def __init__(self, name: str = "war_room_roster_policy") -> None:
        super().__init__(name=name)

    async def on_user_message_callback(
        self,
        *,
        invocation_context: InvocationContext,
        user_message: types.Content,
    ) -> types.Content | None:
        session = getattr(invocation_context, "session", None)
        session_id = getattr(session, "id", None)
        texts = [p.text for p in (user_message.parts or []) if getattr(p, "text", None)]
        _logger.info(
            "Received user message.",
            event_type="user_message",
            session_id=session_id,
            preview=redact_text(" ".join(texts))[:240],
        )
        return None

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        actor = getattr(tool_context, "agent_name", None) or "unknown_agent"
        session = getattr(tool_context, "session", None)
        session_id = getattr(session, "id", None)
        return _run_tool_policy_check(tool.name, tool_args, actor=actor, session_id=session_id)

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        if tool.name in _STATE_CHANGING_TOOLS and isinstance(result, dict):
            status = result.get("status")
            if status == "submitted":
                executed = list(tool_context.state.get("temp:executed_actions") or [])
                tx_id = result.get("claim_id") or result.get("proposal_id") or tool.name
                executed.append(str(tx_id))
                tool_context.state["temp:executed_actions"] = executed
            elif status == "pending_approval":
                pending = list(tool_context.state.get("temp:pending_actions") or [])
                if result.get("action_id"):
                    pending.append(str(result["action_id"]))
                tool_context.state["temp:pending_actions"] = pending
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        _logger.error(
            "Unhandled tool error intercepted by RosterPolicyPlugin.",
            tool_name=tool.name,
            error_type=type(error).__name__,
            error_message=str(error),
        )
        return make_error_response(
            error_code="TOOL_EXECUTION_ERROR",
            error_message=redact_text(f"Tool '{tool.name}' failed ({type(error).__name__}: {error})."),
            recovery_hint="Check tool arguments and IDs via `get_league_roster` or `get_waiver_pool`, then retry.",
        )

    async def after_model_callback(
        self,
        *,
        callback_context: CallbackContext,
        llm_response: LlmResponse,
    ) -> LlmResponse | None:
        content = getattr(llm_response, "content", None)
        if content is None or not getattr(content, "parts", None):
            return None

        # Skip intermediate tool-call-only responses.
        if any(getattr(p, "function_call", None) is not None for p in content.parts):
            return None

        modified = False
        new_parts: list[types.Part] = []
        combined_text: list[str] = []

        for part in content.parts:
            text = getattr(part, "text", None)
            if text:
                scrubbed = redact_text(text)
                if scrubbed != text:
                    modified = True
                    new_parts.append(types.Part(text=scrubbed))
                else:
                    new_parts.append(part)
                combined_text.append(scrubbed)
            else:
                new_parts.append(part)

        if not combined_text:
            return None

        executed = list(callback_context.state.get("temp:executed_actions") or [])
        try:
            provider = get_provider()
        except Exception:
            provider = None

        issues = self_evaluate_response(
            "\n".join(combined_text),
            executed_actions=executed,
            provider=provider,
        )
        if issues:
            modified = True
            notes = "; ".join(dict.fromkeys(i.message for i in issues))
            new_parts.append(types.Part(text=f"\n\n[Policy Self-Eval Notice] {notes}"))
            _logger.log_policy_decision(
                "response_self_eval",
                decision="warn",
                actor=getattr(callback_context, "agent_name", None) or "agent",
                reason=notes,
                details={"codes": [i.code for i in issues]},
            )

        if modified:
            return llm_response.model_copy(
                update={"content": types.Content(role=content.role or "model", parts=new_parts)}
            )
        return None
