"""Scout sub-agent (fast tier, default ``gemini-3.5-flash-lite``): read-only roster, waiver, injury, weather, and bye checks."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from google.adk.agents import LlmAgent

from agent.prompts import SCOUT_AGENT_INSTRUCTION
from agent.tools.insights_tools import get_matchup_and_news
from agent.tools.league_tools import (
    fetch_synthetic_injury_report,
    get_league_roster,
    get_waiver_pool,
)

load_dotenv(override=False)
# Fast, low-cost tier for structured lookups and parsing (replaces deprecated gemini-2.5-flash).
SCOUT_MODEL = os.getenv("WAR_ROOM_FAST_MODEL", "").strip() or "gemini-3.5-flash-lite"

scout_agent = LlmAgent(
    name="scout_agent",
    model=SCOUT_MODEL,
    description=(
        "Read-only scouting specialist for roster audits, waiver-wire pickups, "
        "injury designations, IR eligibility, bye-week traps, and game-day weather risks."
    ),
    instruction=SCOUT_AGENT_INSTRUCTION,
    tools=[
        get_league_roster,
        get_waiver_pool,
        fetch_synthetic_injury_report,
        get_matchup_and_news,
    ],
    output_key="last_scout_report",
)
