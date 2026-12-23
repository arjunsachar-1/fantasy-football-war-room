"""Trade sub-agent (reasoning tier, default ``gemini-3.8-flash``): read-only trade valuation and positional strategy."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from google.adk.agents import LlmAgent

from agent.prompts import TRADE_AGENT_INSTRUCTION
from agent.tools.league_tools import fetch_synthetic_injury_report, get_league_roster
from agent.tools.trade_tools import calculate_trade_value

load_dotenv(override=False)
# Higher-capability reasoning tier for multi-player trade strategy (replaces deprecated
# gemini-2.5-pro; set WAR_ROOM_REASONING_MODEL=gemini-4-neon for frontier reasoning).
TRADE_MODEL = os.getenv("WAR_ROOM_REASONING_MODEL", "").strip() or "gemini-3.8-flash"

trade_agent = LlmAgent(
    name="trade_agent",
    model=TRADE_MODEL,
    description=(
        "Read-only trade valuation and positional-strategy specialist. Evaluates "
        "DynastyProcess-style trade values, 2-for-1 consolidation adjustments, "
        "lopsided trades, roster fit, and counter-offers."
    ),
    instruction=TRADE_AGENT_INSTRUCTION,
    tools=[
        calculate_trade_value,
        get_league_roster,
        fetch_synthetic_injury_report,
    ],
    output_key="last_trade_analysis",
)
