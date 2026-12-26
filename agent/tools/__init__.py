"""Fantasy football tools, strict Pydantic v2 schemas, and data providers."""

from agent.tools.insights_tools import get_matchup_and_news, load_mock_insights
from agent.tools.league_tools import (
    fetch_synthetic_injury_report,
    get_league_roster,
    get_waiver_pool,
    submit_waiver_claim,
)
from agent.tools.providers import (
    FantasyDataProvider,
    MockProvider,
    ProviderError,
    ReadOnlyProviderError,
    SleeperProvider,
    get_provider,
    reset_provider,
    set_provider,
)
from agent.tools.trade_tools import (
    TradeValuationError,
    calculate_trade_value,
    compute_trade_valuation,
    submit_trade_proposal,
)

__all__ = [
    "FantasyDataProvider",
    "MockProvider",
    "ProviderError",
    "ReadOnlyProviderError",
    "SleeperProvider",
    "TradeValuationError",
    "calculate_trade_value",
    "compute_trade_valuation",
    "fetch_synthetic_injury_report",
    "get_league_roster",
    "get_matchup_and_news",
    "get_provider",
    "get_waiver_pool",
    "load_mock_insights",
    "reset_provider",
    "set_provider",
    "submit_trade_proposal",
    "submit_waiver_claim",
]
