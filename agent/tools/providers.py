"""Fantasy data provider abstraction: ``MockProvider`` (default) and read-only ``SleeperProvider``.

``DATA_MODE=mock`` (the default) reads strictly from local synthetic JSON files
under ``data/`` and keeps any approved waiver/trade submissions strictly in
memory so committed fixtures are never mutated.

``DATA_MODE=sleeper`` connects to the public, unauthenticated Sleeper API v1 in
strictly **read-only** mode; all state-changing calls raise
:class:`ReadOnlyProviderError`.
"""

from __future__ import annotations

import abc
import copy
import json
import os
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from agent.observability.logger import get_logger
from agent.observability.pii_redactor import redact_text, register_league_id
from agent.tools.schemas import (
    InjuryReportData,
    LeagueData,
    Player,
    Position,
    RosterSettings,
    TeamRoster,
    TradeValueEntry,
    WaiverPlayer,
    WaiverPoolData,
)

_logger = get_logger("providers")
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DATA_DIR = _REPO_ROOT / "data"
_VALID_POSITIONS = frozenset({"QB", "RB", "WR", "TE", "K", "DEF"})


class ProviderError(RuntimeError):
    """Structured provider failure carrying an error code and recovery hint."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "PROVIDER_ERROR",
        recovery_hint: str = "Verify DATA_MODE and data source availability, then retry.",
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.recovery_hint = recovery_hint


class ReadOnlyProviderError(ProviderError):
    """Raised when a state-changing action is attempted on a read-only provider."""

    def __init__(self, provider_mode: str, action: str) -> None:
        super().__init__(
            f"Provider '{provider_mode}' is strictly read-only and cannot execute '{action}'.",
            error_code="READ_ONLY_PROVIDER",
            recovery_hint=(
                "Set DATA_MODE=mock to simulate waiver claims and trade proposals, "
                "or submit the approved move directly inside the Sleeper app."
            ),
        )


class FantasyDataProvider(abc.ABC):
    """Abstract interface implemented by fantasy football data adapters."""

    mode: str
    is_read_only: bool
    is_synthetic: bool

    @abc.abstractmethod
    def get_league(self) -> LeagueData:
        """Return the current league snapshot."""

    @abc.abstractmethod
    def get_injury_report(self) -> InjuryReportData:
        """Return the current week's injury designations and weather reports."""

    @abc.abstractmethod
    def get_waiver_pool(self) -> WaiverPoolData:
        """Return available waiver players and trade values."""

    @abc.abstractmethod
    def record_waiver_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        """Persist a human-approved waiver claim (or raise ``ReadOnlyProviderError``)."""

    @abc.abstractmethod
    def record_trade_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """Persist a human-approved trade proposal (or raise ``ReadOnlyProviderError``)."""

    @abc.abstractmethod
    def list_transactions(self) -> list[dict[str, Any]]:
        """Return recorded transactions for the current provider instance."""

    def get_team_roster(self, team_id: str) -> TeamRoster | None:
        """Look up a team roster by ``team_id``."""
        league = self.get_league()
        for team in league.teams:
            if team.team_id == team_id:
                return team
        return None

    def find_player(self, player_id: str) -> tuple[Player | WaiverPlayer | None, str | None]:
        """Locate a player across all rosters and the waiver pool.

        Returns ``(player, owner_team_id)`` where ``owner_team_id`` is ``None``
        for available waiver players, or ``(None, None)`` if not found.
        """
        league = self.get_league()
        for team in league.teams:
            for player in team.players:
                if player.player_id == player_id:
                    return player, team.team_id
        waiver_pool = self.get_waiver_pool()
        for wp in waiver_pool.waiver_players:
            if wp.player_id == player_id:
                return wp, None
        return None, None

    def get_trade_value(self, player_id: str) -> TradeValueEntry | None:
        """Return the DynastyProcess-style trade value entry for ``player_id``."""
        waiver_pool = self.get_waiver_pool()
        entry = waiver_pool.trade_values.get(player_id)
        if entry is not None:
            return entry
        player, _ = self.find_player(player_id)
        if player is None:
            return None
        v1 = player.trade_value
        v2 = int(round(v1 * 1.38)) if player.position == "QB" else int(round(v1 * 0.96))
        return TradeValueEntry(
            player_id=player.player_id,
            player_name=player.name,
            position=player.position,
            value_1qb_ppr=v1,
            value_2qb_ppr=v2,
            tier=6,
            positional_rank=f"{player.position}?",
            trend_30d=0,
        )


class MockProvider(FantasyDataProvider):
    """Default synthetic data provider backed by ``data/mock_*.json``."""

    mode = "mock"
    is_read_only = False
    is_synthetic = True

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
        self._lock = threading.RLock()
        self._league: LeagueData | None = None
        self._injuries: InjuryReportData | None = None
        self._waivers: WaiverPoolData | None = None
        self._transactions: list[dict[str, Any]] = []
        self._load()

    def _read_json(self, filename: str) -> dict[str, Any]:
        path = self._data_dir / filename
        if not path.is_file():
            raise ProviderError(
                f"Synthetic dataset file not found: {filename}",
                error_code="MOCK_DATA_MISSING",
                recovery_hint=f"Ensure `data/{filename}` exists at the repository root.",
            )
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"Malformed JSON in synthetic dataset {filename}: {exc.msg}",
                error_code="MOCK_DATA_INVALID",
                recovery_hint=f"Fix JSON syntax in `data/{filename}` and reload the provider.",
            ) from exc

    def _load(self) -> None:
        with self._lock:
            league = LeagueData.model_validate(self._read_json("mock_league.json"))
            injuries = InjuryReportData.model_validate(self._read_json("mock_injuries.json"))
            waivers = WaiverPoolData.model_validate(self._read_json("mock_waiver_pool.json"))
            self._league = league
            self._injuries = injuries
            self._waivers = waivers
            self._transactions = []
            register_league_id(league.league_id)

    def reset(self) -> None:
        """Reload synthetic fixtures and clear in-memory simulated transactions."""
        self._load()

    def get_league(self) -> LeagueData:
        with self._lock:
            assert self._league is not None
            return self._league.model_copy(deep=True)

    def get_injury_report(self) -> InjuryReportData:
        with self._lock:
            assert self._injuries is not None
            return self._injuries.model_copy(deep=True)

    def get_waiver_pool(self) -> WaiverPoolData:
        with self._lock:
            assert self._waivers is not None
            return self._waivers.model_copy(deep=True)

    def record_waiver_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        """Record an approved synthetic waiver claim in memory and reserve FAAB."""
        with self._lock:
            assert self._league is not None
            team_id = claim["team_id"]
            faab_bid = int(claim.get("faab_bid", 0))
            add_id = claim["add_player_id"]

            for tx in self._transactions:
                if (
                    tx["type"] == "waiver_claim"
                    and tx["team_id"] == team_id
                    and tx["add_player_id"] == add_id
                    and tx["status"] == "submitted"
                ):
                    raise ProviderError(
                        f"A waiver claim for player '{add_id}' is already submitted for '{team_id}'.",
                        error_code="DUPLICATE_WAIVER_CLAIM",
                        recovery_hint="Choose a different waiver target or reset the mock session.",
                    )

            target_team = next((t for t in self._league.teams if t.team_id == team_id), None)
            if target_team is None:
                raise ProviderError(
                    f"Team '{team_id}' not found in mock league.",
                    error_code="TEAM_NOT_FOUND",
                    recovery_hint="Call `get_league_roster` with `include_all_teams=True` for valid team IDs.",
                )
            if faab_bid > target_team.faab_remaining:
                raise ProviderError(
                    f"FAAB bid ${faab_bid} exceeds remaining budget ${target_team.faab_remaining}.",
                    error_code="INSUFFICIENT_FAAB",
                    recovery_hint=f"Lower `faab_bid` to at most ${target_team.faab_remaining}.",
                )

            target_team.faab_remaining -= faab_bid
            record = {
                "claim_id": f"wc_{uuid.uuid4().hex[:10]}",
                "type": "waiver_claim",
                "status": "submitted",
                "submitted_at": datetime.now(UTC).isoformat(),
                "is_synthetic": True,
                "faab_remaining_after": target_team.faab_remaining,
                **copy.deepcopy(claim),
            }
            self._transactions.append(record)
            return copy.deepcopy(record)

    def record_trade_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """Record an approved synthetic trade proposal in memory."""
        with self._lock:
            record = {
                "proposal_id": f"tp_{uuid.uuid4().hex[:10]}",
                "type": "trade_proposal",
                "status": "submitted",
                "submitted_at": datetime.now(UTC).isoformat(),
                "is_synthetic": True,
                **copy.deepcopy(proposal),
            }
            self._transactions.append(record)
            return copy.deepcopy(record)

    def list_transactions(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._transactions)


class SleeperProvider(FantasyDataProvider):
    """Optional, strictly **read-only** adapter for the public Sleeper API v1.

    Uses only unauthenticated public GET endpoints; never reads or sends cookies
    or credentials, and rejects all write operations.
    """

    mode = "sleeper"
    is_read_only = True
    is_synthetic = False
    BASE_URL = "https://api.sleeper.app/v1"

    def __init__(
        self,
        league_id: str | None = None,
        *,
        user_team_id: str | None = None,
        timeout_seconds: float = 10.0,
        http_client: httpx.Client | None = None,
        player_catalog: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        resolved = (league_id or os.getenv("SLEEPER_LEAGUE_ID", "")).strip()
        if not resolved:
            raise ProviderError(
                "DATA_MODE=sleeper requires SLEEPER_LEAGUE_ID to be set.",
                error_code="MISSING_SLEEPER_LEAGUE_ID",
                recovery_hint=(
                    "Set SLEEPER_LEAGUE_ID in your local `.env` for read-only Sleeper access, "
                    "or switch back to DATA_MODE=mock."
                ),
            )
        self._league_id = resolved
        self._user_team_id = user_team_id
        self._timeout = timeout_seconds
        self._client = http_client
        self._player_catalog = player_catalog or {}
        register_league_id(resolved)

    def _get_json(self, path: str) -> Any:
        url = f"{self.BASE_URL}{path}"
        try:
            if self._client is not None:
                resp = self._client.get(url, timeout=self._timeout)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    resp = client.get(url)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            raise ProviderError(
                redact_text(f"Sleeper API returned HTTP {exc.response.status_code} for {path}."),
                error_code="SLEEPER_HTTP_ERROR",
                recovery_hint=(
                    "Verify SLEEPER_LEAGUE_ID refers to a valid public Sleeper league, "
                    "or switch to DATA_MODE=mock."
                ),
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                redact_text(f"Failed to reach Sleeper API ({type(exc).__name__})."),
                error_code="SLEEPER_NETWORK_ERROR",
                recovery_hint="Check network connectivity or switch to DATA_MODE=mock.",
            ) from exc

    def _map_position(self, raw: str | None) -> Position:
        upper = (raw or "WR").upper()
        if upper in _VALID_POSITIONS:
            return upper  # type: ignore[return-value]
        return "WR"

    def _map_status(self, raw: str | None) -> str:
        mapping = {
            "IR": "IR",
            "PUP": "PUP",
            "OUT": "OUT",
            "DOUBTFUL": "DOUBTFUL",
            "QUESTIONABLE": "QUESTIONABLE",
        }
        return mapping.get((raw or "").strip().upper(), "ACTIVE")

    def get_league(self) -> LeagueData:
        state = self._get_json("/state/nfl") or {}
        league_raw = self._get_json(f"/league/{self._league_id}") or {}
        rosters_raw = self._get_json(f"/league/{self._league_id}/rosters") or []
        users_raw = self._get_json(f"/league/{self._league_id}/users") or []

        users_by_id = {str(u.get("user_id")): u for u in users_raw if isinstance(u, dict)}
        roster_positions: list[str] = league_raw.get("roster_positions") or []
        starters_cfg: dict[str, int] = {}
        bench_slots = 0
        for slot in roster_positions:
            if slot == "BN":
                bench_slots += 1
            else:
                starters_cfg[slot] = starters_cfg.get(slot, 0) + 1
        settings_raw = league_raw.get("settings") or {}
        ir_slots = int(settings_raw.get("reserve_slots", 1) or 0)
        faab_budget = int(settings_raw.get("waiver_budget", 100) or 100)
        max_active = max(1, len(roster_positions)) if roster_positions else 15

        teams: list[TeamRoster] = []
        for r in rosters_raw:
            rid = f"roster_{r.get('roster_id', len(teams) + 1)}"
            owner = users_by_id.get(str(r.get("owner_id", "")), {})
            meta = owner.get("metadata") or {}
            r_settings = r.get("settings") or {}
            starters_set = {str(pid) for pid in (r.get("starters") or []) if pid and pid != "0"}
            reserve_set = {str(pid) for pid in (r.get("reserve") or []) if pid}
            players: list[Player] = []
            for pid_raw in r.get("players") or []:
                pid = str(pid_raw)
                info = self._player_catalog.get(pid, {})
                pos = self._map_position(info.get("position"))
                slot = "IR" if pid in reserve_set else (pos if pid in starters_set else "BN")
                players.append(
                    Player(
                        player_id=pid,
                        name=str(info.get("full_name") or f"Sleeper Player {pid}"),
                        position=pos,
                        nfl_team=str(info.get("team") or "FA")[:8],
                        bye_week=info.get("bye_week"),
                        status=self._map_status(info.get("injury_status")),  # type: ignore[arg-type]
                        roster_slot=slot,  # type: ignore[arg-type]
                        trade_value=int(info.get("trade_value", 0) or 0),
                    )
                )
            wins = int(r_settings.get("wins", 0) or 0)
            losses = int(r_settings.get("losses", 0) or 0)
            waiver_used = int(r_settings.get("waiver_budget_used", 0) or 0)
            teams.append(
                TeamRoster(
                    team_id=rid,
                    team_name=str(meta.get("team_name") or owner.get("display_name") or rid),
                    manager_handle=str(owner.get("display_name") or rid),
                    record=f"{wins}-{losses}",
                    points_for=float(r_settings.get("fpts", 0) or 0.0),
                    faab_remaining=max(0, faab_budget - waiver_used),
                    waiver_priority=max(1, int(r_settings.get("waiver_position", 1) or 1)),
                    players=players,
                )
            )

        season = int(league_raw.get("season") or state.get("season") or 2026)
        week = max(1, min(22, int(state.get("week") or 1)))
        default_user_team = self._user_team_id or (teams[0].team_id if teams else "roster_1")

        return LeagueData(
            league_id=self._league_id,
            league_name=str(league_raw.get("name") or "Sleeper League"),
            season=season,
            current_week=week,
            user_team_id=default_user_team,
            is_synthetic=False,
            roster_settings=RosterSettings(
                scoring="PPR" if (league_raw.get("scoring_settings") or {}).get("rec") == 1 else "CUSTOM",
                starters=starters_cfg or {"QB": 1, "RB": 2, "WR": 2, "TE": 1, "FLEX": 1},
                bench_slots=bench_slots,
                max_active_roster=max_active,
                ir_slots=ir_slots,
                faab_budget=faab_budget,
                trade_deadline_week=max(1, min(18, int(settings_raw.get("trade_deadline", 12) or 12))),
            ),
            teams=teams,
        )

    def get_injury_report(self) -> InjuryReportData:
        state = self._get_json("/state/nfl") or {}
        season = int(state.get("season") or 2026)
        week = max(1, min(22, int(state.get("week") or 1)))
        return InjuryReportData(
            season=season,
            week=week,
            updated_at=datetime.now(UTC).isoformat(),
            is_synthetic=False,
            bye_teams=[],
            injuries=[],
            weather_reports=[],
        )

    def get_waiver_pool(self) -> WaiverPoolData:
        state = self._get_json("/state/nfl") or {}
        trending = self._get_json("/players/nfl/trending/add?lookback_hours=24&limit=15") or []
        season = int(state.get("season") or 2026)
        week = max(1, min(22, int(state.get("week") or 1)))
        waivers: list[WaiverPlayer] = []
        for item in trending:
            pid = str(item.get("player_id", "")).strip()
            if not pid:
                continue
            info = self._player_catalog.get(pid, {})
            waivers.append(
                WaiverPlayer(
                    player_id=pid,
                    name=str(info.get("full_name") or f"Sleeper Player {pid}"),
                    position=self._map_position(info.get("position")),
                    nfl_team=str(info.get("team") or "FA")[:8],
                    status=self._map_status(info.get("injury_status")),  # type: ignore[arg-type]
                    scouting_note=f"Trending add on Sleeper ({item.get('count', 0)} adds / 24h).",
                )
            )
        return WaiverPoolData(
            season=season,
            week=week,
            updated_at=datetime.now(UTC).isoformat(),
            is_synthetic=False,
            valuation_scale="Sleeper read-only (no external trade values configured)",
            waiver_players=waivers,
            trade_values={},
        )

    def record_waiver_claim(self, claim: dict[str, Any]) -> dict[str, Any]:
        raise ReadOnlyProviderError(self.mode, "submit_waiver_claim")

    def record_trade_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        raise ReadOnlyProviderError(self.mode, "submit_trade_proposal")

    def list_transactions(self) -> list[dict[str, Any]]:
        return []


_provider_lock = threading.RLock()
_active_provider: FantasyDataProvider | None = None


def get_provider(
    mode: str | None = None,
    *,
    force_reload: bool = False,
) -> FantasyDataProvider:
    """Return the active :class:`FantasyDataProvider` (defaults strictly to ``mock``)."""
    global _active_provider
    resolved_mode = (mode or os.getenv("DATA_MODE", "mock") or "mock").strip().lower()

    with _provider_lock:
        if (
            _active_provider is not None
            and not force_reload
            and (mode is None or _active_provider.mode == resolved_mode)
            and _active_provider.mode == resolved_mode
        ):
            return _active_provider

        if resolved_mode == "mock":
            _active_provider = MockProvider()
        elif resolved_mode == "sleeper":
            _active_provider = SleeperProvider()
        else:
            raise ProviderError(
                f"Unsupported DATA_MODE '{resolved_mode}'.",
                error_code="INVALID_DATA_MODE",
                recovery_hint="Set DATA_MODE to 'mock' (default) or 'sleeper' (read-only).",
            )
        _logger.debug("Initialized fantasy data provider.", data_mode=_active_provider.mode)
        return _active_provider


def set_provider(provider: FantasyDataProvider) -> None:
    """Override the active provider (useful for tests and evals)."""
    global _active_provider
    with _provider_lock:
        _active_provider = provider


def reset_provider() -> None:
    """Reset the active provider; reloads ``MockProvider`` cleanly if active."""
    global _active_provider
    with _provider_lock:
        if isinstance(_active_provider, MockProvider):
            _active_provider.reset()
        else:
            _active_provider = None
