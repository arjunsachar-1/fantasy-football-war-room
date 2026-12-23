"""Roster sub-agent (fast tier, default ``gemini-3.5-flash-lite``): policy-checked, HITL-gated roster mutations."""

from __future__ import annotations

import os

from dotenv import load_dotenv
from google.adk.agents import LlmAgent

from agent.guardrails.policy_plugin import roster_agent_before_tool_guard
from agent.prompts import ROSTER_AGENT_INSTRUCTION
from agent.tools.league_tools import get_league_roster, get_waiver_pool, submit_waiver_claim
from agent.tools.trade_tools import submit_trade_proposal

load_dotenv(override=False)
# Fast, low-cost tier for deterministic policy-checked, HITL-gated execution.
ROSTER_MODEL = os.getenv("WAR_ROOM_FAST_MODEL", "").strip() or "gemini-3.5-flash-lite"

roster_agent = LlmAgent(
    name="roster_agent",
    model=ROSTER_MODEL,
    description=(
        "Execution specialist for submitting FAAB waiver claims and trade proposals. "
        "Enforces deterministic roster-legality/IR policy checks and a mandatory "
        "human-in-the-loop (HITL) confirmation gate before any state change."
    ),
    instruction=ROSTER_AGENT_INSTRUCTION,
    tools=[
        submit_waiver_claim,
        submit_trade_proposal,
        get_league_roster,
        get_waiver_pool,
    ],
    before_tool_callback=roster_agent_before_tool_guard,
    output_key="last_roster_action",
)
