"""Strict Pydantic v2 domain, input, and output schemas for War Room tools.

Every model inherits from :class:`StrictModel` which enforces
``ConfigDict(extra="forbid", str_strip_whitespace=True)`` so unexpected fields
fail validation cleanly instead of being silently ignored.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

Position = Literal["QB", "RB", "WR", "TE", "K", "DEF"]
RosterSlot = Literal["QB", "RB", "WR", "TE", "FLEX", "K", "DEF", "BN", "IR"]
InjuryStatus = Literal["ACTIVE", "QUESTIONABLE", "DOUBTFUL", "OUT", "IR", "PUP"]
PracticeStatus = Literal["FP", "LP", "DNP", "UNKNOWN"]
WeatherRiskLevel = Literal["LOW", "MODERATE", "HIGH", "SEVERE"]
VenueType = Literal["outdoor", "dome", "retractable_closed", "retractable_open"]
WaiverTargetSlot = Literal["ACTIVE", "BN", "IR"]
WaiverSortBy = Literal["projected_points_week", "trade_value", "season_avg_ppg"]
TradeFormat = Literal["1qb_ppr", "2qb_ppr"]
TradeVerdict = Literal[
    "STRONG_ACCEPT",
    "FAIR_ACCEPT",
    "EVEN",
    "SLIGHT_OVERPAY",
    "LOPSIDED_REJECT",
]
MutationStatus = Literal["submitted", "pending_approval", "blocked_by_policy", "rejected"]

WEATHER_RISK_ORDER: dict[str, int] = {
    "LOW": 0,
    "MODERATE": 1,
    "HIGH": 2,
    "SEVERE": 3,
}

_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"


class StrictModel(BaseModel):
    """Base model forbidding unexpected fields across all tool contracts."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Error & policy schemas
# ---------------------------------------------------------------------------


class ToolErrorResponse(StrictModel):
    """Standard structured error returned by tools instead of raising."""

    status: Literal["error"] = "error"
    error_code: str = Field(min_length=1, max_length=64)
    error_message: str = Field(min_length=1)
    recovery_hint: str = Field(min_length=1)
    details: dict[str, Any] = Field(default_factory=dict)


class PolicyIssue(StrictModel):
    """A single blocking violation or non-blocking warning from policy checks."""

    code: str
    severity: Literal["BLOCK", "WARN"]
    message: str
    recovery_hint: str


def make_error_response(
    error_code: str,
    error_message: str,
    recovery_hint: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build and validate a serialized :class:`ToolErrorResponse`."""
    return ToolErrorResponse(
        error_code=error_code,
        error_message=error_message,
        recovery_hint=recovery_hint,
        details=details or {},
    ).model_dump(mode="json")


def validation_error_response(exc: ValidationError, *, tool_name: str) -> dict[str, Any]:
    """Convert a Pydantic ``ValidationError`` into a structured tool error dict."""
    issues = [
        {
            "field": ".".join(str(part) for part in err.get("loc", ())) or "<root>",
            "message": err.get("msg", "Invalid value"),
            "type": err.get("type", "value_error"),
        }
        for err in exc.errors()
    ]
    summary = "; ".join(f"{i['field']}: {i['message']}" for i in issues[:5])
    return make_error_response(
        error_code="INVALID_INPUT",
        error_message=f"Invalid arguments for {tool_name}: {summary}",
        recovery_hint=(
            f"Check the parameter names, types, and allowed values for `{tool_name}` "
            "and remove any unsupported extra fields before retrying."
        ),
        details={"validation_errors": issues},
    )


# ---------------------------------------------------------------------------
# Core domain schemas (matching data/*.json)
# ---------------------------------------------------------------------------


class Player(StrictModel):
    """A rostered fantasy football player."""

    player_id: str = Field(pattern=_ID_PATTERN)
    name: str = Field(min_length=1, max_length=120)
    position: Position
    nfl_team: str = Field(min_length=2, max_length=8)
    bye_week: int | None = Field(default=None, ge=1, le=18)
    status: InjuryStatus = "ACTIVE"
    roster_slot: RosterSlot = "BN"
    projected_points_week: float = Field(default=0.0, ge=0.0, le=100.0)
    season_avg_ppg: float = Field(default=0.0, ge=0.0, le=100.0)
    trade_value: int = Field(default=0, ge=0, le=15000)
    undroppable: bool = False
    age: int | None = Field(default=None, ge=18, le=50)


class RosterSettings(StrictModel):
    """League-wide scoring and roster legality settings."""

    scoring: str = "PPR"
    starters: dict[str, int]
    bench_slots: int = Field(ge=0, le=30)
    max_active_roster: int = Field(ge=1, le=40)
    ir_slots: int = Field(default=1, ge=0, le=10)
    min_position_counts: dict[str, int] = Field(default_factory=dict)
    max_position_counts: dict[str, int] = Field(default_factory=dict)
    ir_eligible_statuses: list[InjuryStatus] = Field(default_factory=lambda: ["IR", "PUP"])
    faab_budget: int = Field(default=100, ge=0, le=10000)
    trade_deadline_week: int = Field(default=12, ge=1, le=18)


class TeamRoster(StrictModel):
    """A single fantasy team's metadata and players."""

    team_id: str = Field(pattern=_ID_PATTERN)
    team_name: str = Field(min_length=1, max_length=120)
    manager_handle: str = Field(min_length=1, max_length=80)
    record: str = "0-0"
    points_for: float = Field(default=0.0, ge=0.0)
    faab_remaining: int = Field(default=0, ge=0, le=10000)
    waiver_priority: int = Field(default=1, ge=1, le=32)
    players: list[Player] = Field(default_factory=list)


class LeagueData(StrictModel):
    """Complete league snapshot."""

    league_id: str = Field(min_length=1, max_length=64)
    league_name: str = Field(min_length=1, max_length=160)
    season: int = Field(ge=2000, le=2100)
    current_week: int = Field(ge=1, le=22)
    user_team_id: str = Field(pattern=_ID_PATTERN)
    is_synthetic: bool = True
    roster_settings: RosterSettings
    teams: list[TeamRoster] = Field(default_factory=list)


class InjuryEntry(StrictModel):
    """Player-level injury designation and IR eligibility."""

    player_id: str = Field(pattern=_ID_PATTERN)
    player_name: str
    position: Position
    nfl_team: str
    status: InjuryStatus
    injury_type: str
    practice_status: PracticeStatus = "UNKNOWN"
    estimated_return_week: int | None = Field(default=None, ge=1, le=22)
    ir_eligible: bool = False
    notes: str = ""


class WeatherReport(StrictModel):
    """Game-level weather risk report for the active week."""

    game_id: str
    week: int = Field(ge=1, le=22)
    home_team: str
    away_team: str
    venue_type: VenueType
    conditions: str
    temp_f: int = Field(ge=-40, le=130)
    wind_mph: int = Field(ge=0, le=150)
    precip_prob_pct: int = Field(ge=0, le=100)
    risk_level: WeatherRiskLevel
    fantasy_impact: str


class InjuryReportData(StrictModel):
    """Complete weekly injury and weather dataset."""

    season: int = Field(ge=2000, le=2100)
    week: int = Field(ge=1, le=22)
    updated_at: str
    is_synthetic: bool = True
    bye_teams: list[str] = Field(default_factory=list)
    injuries: list[InjuryEntry] = Field(default_factory=list)
    weather_reports: list[WeatherReport] = Field(default_factory=list)


class WaiverPlayer(StrictModel):
    """An unrostered player available on the waiver wire."""

    player_id: str = Field(pattern=_ID_PATTERN)
    name: str = Field(min_length=1, max_length=120)
    position: Position
    nfl_team: str = Field(min_length=2, max_length=8)
    bye_week: int | None = Field(default=None, ge=1, le=18)
    status: InjuryStatus = "ACTIVE"
    projected_points_week: float = Field(default=0.0, ge=0.0, le=100.0)
    season_avg_ppg: float = Field(default=0.0, ge=0.0, le=100.0)
    trade_value: int = Field(default=0, ge=0, le=15000)
    faab_suggested_bid: int = Field(default=0, ge=0, le=10000)
    roster_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    age: int | None = Field(default=None, ge=18, le=50)
    scouting_note: str = ""


class TradeValueEntry(StrictModel):
    """DynastyProcess-style trade value entry for a single player."""

    player_id: str = Field(pattern=_ID_PATTERN)
    player_name: str
    position: Position
    value_1qb_ppr: int = Field(ge=0, le=15000)
    value_2qb_ppr: int = Field(ge=0, le=15000)
    tier: int = Field(ge=1, le=10)
    positional_rank: str
    trend_30d: int = 0


class WaiverPoolData(StrictModel):
    """Available waiver players plus the league-wide trade value table."""

    season: int = Field(ge=2000, le=2100)
    week: int = Field(ge=1, le=22)
    updated_at: str
    is_synthetic: bool = True
    valuation_scale: str
    replacement_level_value: int = Field(default=900, ge=0, le=5000)
    waiver_players: list[WaiverPlayer] = Field(default_factory=list)
    trade_values: dict[str, TradeValueEntry] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Strict tool INPUT schemas
# ---------------------------------------------------------------------------


class GetLeagueRosterInput(StrictModel):
    """Input schema for ``get_league_roster``."""

    team_id: str | None = Field(default=None, pattern=_ID_PATTERN)
    include_all_teams: bool = False
    include_waiver_pool: bool = False
    position_filter: Position | None = None
    max_waiver_results: int = Field(default=15, ge=1, le=50)


class GetWaiverPoolInput(StrictModel):
    """Input schema for ``get_waiver_pool``."""

    position: Position | None = None
    exclude_bye_week: bool = False
    exclude_ir_and_out: bool = False
    sort_by: WaiverSortBy = "projected_points_week"
    limit: int = Field(default=10, ge=1, le=50)


class FetchInjuryReportInput(StrictModel):
    """Input schema for ``fetch_synthetic_injury_report``."""

    player_ids: list[str] | None = Field(default=None, max_length=50)
    team_code: str | None = Field(default=None, min_length=2, max_length=8)
    status_filter: InjuryStatus | None = None
    include_weather: bool = True
    min_weather_risk: WeatherRiskLevel | None = None


class SubmitWaiverClaimInput(StrictModel):
    """Input schema for ``submit_waiver_claim``."""

    add_player_id: str = Field(pattern=_ID_PATTERN)
    drop_player_id: str | None = Field(default=None, pattern=_ID_PATTERN)
    team_id: str = Field(default="team_01", pattern=_ID_PATTERN)
    faab_bid: int = Field(default=0, ge=0, le=10000)
    target_slot: WaiverTargetSlot = "BN"
    reason: str = Field(default="", max_length=500)
    approval_token: str | None = Field(default=None, max_length=128)


class CalculateTradeValueInput(StrictModel):
    """Input schema for ``calculate_trade_value``."""

    give_player_ids: list[str] = Field(min_length=1, max_length=5)
    receive_player_ids: list[str] = Field(min_length=1, max_length=5)
    team_id: str = Field(default="team_01", pattern=_ID_PATTERN)
    partner_team_id: str | None = Field(default=None, pattern=_ID_PATTERN)
    trade_format: TradeFormat = "1qb_ppr"


class SubmitTradeProposalInput(StrictModel):
    """Input schema for ``submit_trade_proposal``."""

    to_team_id: str = Field(pattern=_ID_PATTERN)
    give_player_ids: list[str] = Field(min_length=1, max_length=5)
    receive_player_ids: list[str] = Field(min_length=1, max_length=5)
    from_team_id: str = Field(default="team_01", pattern=_ID_PATTERN)
    message: str = Field(default="", max_length=500)
    acknowledge_lopsided: bool = False
    approval_token: str | None = Field(default=None, max_length=128)


# ---------------------------------------------------------------------------
# Strict tool OUTPUT schemas
# ---------------------------------------------------------------------------


class RosterAlert(StrictModel):
    """Actionable alert detected during a roster audit."""

    severity: Literal["CRITICAL", "WARNING", "INFO"]
    code: str
    player_id: str | None = None
    player_name: str | None = None
    message: str


class TeamSummary(StrictModel):
    """Compact summary of a team in the league."""

    team_id: str
    team_name: str
    manager_handle: str
    record: str
    points_for: float
    faab_remaining: int
    waiver_priority: int
    active_count: int
    ir_count: int
    position_counts: dict[str, int]


class EnrichedWaiverPlayer(WaiverPlayer):
    """Waiver player annotated with current-week bye, IR, and weather flags."""

    on_bye_this_week: bool = False
    ir_eligible: bool = False
    weather_risk: WeatherRiskLevel | None = None
    weather_summary: str | None = None
    risk_flags: list[str] = Field(default_factory=list)


class GetLeagueRosterOutput(StrictModel):
    """Output schema for ``get_league_roster``."""

    status: Literal["ok"] = "ok"
    data_mode: str
    is_synthetic: bool
    league_name: str
    season: int
    current_week: int
    user_team_id: str
    roster_settings: RosterSettings
    team: TeamRoster
    active_roster_count: int
    ir_roster_count: int
    position_counts: dict[str, int]
    alerts: list[RosterAlert] = Field(default_factory=list)
    all_teams_summary: list[TeamSummary] | None = None
    waiver_pool: list[EnrichedWaiverPlayer] | None = None


class GetWaiverPoolOutput(StrictModel):
    """Output schema for ``get_waiver_pool``."""

    status: Literal["ok"] = "ok"
    data_mode: str
    is_synthetic: bool
    season: int
    current_week: int
    bye_teams: list[str]
    total_available: int
    returned_count: int
    players: list[EnrichedWaiverPlayer]


class FetchInjuryReportOutput(StrictModel):
    """Output schema for ``fetch_synthetic_injury_report``."""

    status: Literal["ok"] = "ok"
    data_mode: str
    is_synthetic: bool
    season: int
    week: int
    updated_at: str
    bye_teams: list[str]
    injuries: list[InjuryEntry]
    healthy_checked_player_ids: list[str] = Field(default_factory=list)
    weather_reports: list[WeatherReport] = Field(default_factory=list)
    note: str | None = None


class SubmitWaiverClaimOutput(StrictModel):
    """Output schema for ``submit_waiver_claim``."""

    status: MutationStatus
    data_mode: str
    is_synthetic: bool
    requires_human_approval: bool = False
    action_id: str | None = None
    claim_id: str | None = None
    team_id: str
    add_player_id: str
    add_player_name: str | None = None
    drop_player_id: str | None = None
    drop_player_name: str | None = None
    faab_bid: int
    faab_remaining_after: int | None = None
    target_slot: WaiverTargetSlot
    summary: str
    confirmation_prompt: str | None = None
    violations: list[PolicyIssue] = Field(default_factory=list)
    warnings: list[PolicyIssue] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    recovery_hint: str | None = None


class TradePlayerValuation(StrictModel):
    """Per-player valuation line item inside a trade analysis."""

    player_id: str
    name: str
    position: Position
    nfl_team: str
    owner_team_id: str | None = None
    status: InjuryStatus
    bye_week: int | None = None
    on_bye_this_week: bool = False
    value: int
    tier: int
    positional_rank: str
    trend_30d: int = 0
    projected_points_week: float = 0.0
    season_avg_ppg: float = 0.0


class TradeSideSummary(StrictModel):
    """Aggregated valuation for one side of a trade."""

    players: list[TradePlayerValuation]
    player_count: int
    raw_value: int
    roster_spot_adjustment: int = 0
    stud_premium_adjustment: int = 0
    adjusted_value: int


class PositionalImpact(StrictModel):
    """Before/after position counts for the evaluating team."""

    before_counts: dict[str, int]
    after_counts: dict[str, int]
    active_roster_before: int
    active_roster_after: int
    max_active_roster: int
    roster_legal_after: bool
    notes: list[str] = Field(default_factory=list)


class CalculateTradeValueOutput(StrictModel):
    """Output schema for ``calculate_trade_value``."""

    status: Literal["ok"] = "ok"
    data_mode: str
    is_synthetic: bool
    trade_format: TradeFormat
    current_week: int
    team_id: str
    partner_team_id: str | None = None
    give: TradeSideSummary
    receive: TradeSideSummary
    raw_delta: int
    adjusted_delta: int
    delta_pct: float
    fairness_score: int = Field(ge=0, le=100)
    verdict: TradeVerdict
    is_lopsided: bool
    lopsided_direction: Literal["against_user", "in_favor_of_user"] | None = None
    positional_impact: PositionalImpact
    risk_flags: list[str] = Field(default_factory=list)
    ownership_warnings: list[str] = Field(default_factory=list)
    recommendation: str


class SubmitTradeProposalOutput(StrictModel):
    """Output schema for ``submit_trade_proposal``."""

    status: MutationStatus
    data_mode: str
    is_synthetic: bool
    requires_human_approval: bool = False
    action_id: str | None = None
    proposal_id: str | None = None
    from_team_id: str
    to_team_id: str
    give_player_ids: list[str]
    receive_player_ids: list[str]
    verdict: TradeVerdict | None = None
    adjusted_delta: int | None = None
    delta_pct: float | None = None
    summary: str
    confirmation_prompt: str | None = None
    violations: list[PolicyIssue] = Field(default_factory=list)
    warnings: list[PolicyIssue] = Field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    recovery_hint: str | None = None
