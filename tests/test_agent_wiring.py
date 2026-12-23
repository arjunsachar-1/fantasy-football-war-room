"""Unit tests for ADK multi-agent wiring, model routing, and the golden eval suite."""

from __future__ import annotations

import os

import agent
from agent.guardrails.policy_plugin import RosterPolicyPlugin
from agent.memory.async_memory import MemoryConsolidationPlugin
from agent.observability.tracing import TracingPlugin
from evals.run_evals import build_report, run_suite


def _tool_names(llm_agent) -> set[str]:
    names: set[str] = set()
    for t in llm_agent.tools or []:
        names.add(getattr(t, "name", None) or getattr(t, "__name__", str(t)))
    return names


def test_adk_app_and_plugins_wired() -> None:
    assert agent.app.name == "agent"
    assert agent.app.root_agent is agent.root_agent
    assert agent.root_agent.name == "war_room_coordinator"
    assert agent.app.events_compaction_config is not None

    plugin_types = {type(p) for p in (agent.app.plugins or [])}
    assert {TracingPlugin, RosterPolicyPlugin, MemoryConsolidationPlugin} <= plugin_types


def test_sub_agent_routing_and_least_privilege_tools() -> None:
    subs = {sa.name: sa for sa in agent.root_agent.sub_agents}
    assert set(subs) == {"scout_agent", "trade_agent", "roster_agent"}

    mutation_tools = {"submit_waiver_claim", "submit_trade_proposal"}
    assert _tool_names(agent.root_agent) & mutation_tools == set()
    assert _tool_names(subs["scout_agent"]) & mutation_tools == set()
    assert _tool_names(subs["trade_agent"]) & mutation_tools == set()
    assert mutation_tools <= _tool_names(subs["roster_agent"])

    # Two-tier strategic model routing when using defaults.
    if not os.getenv("WAR_ROOM_FAST_MODEL") and not os.getenv("WAR_ROOM_REASONING_MODEL"):
        assert subs["scout_agent"].model == subs["roster_agent"].model == agent.root_agent.model
        assert subs["trade_agent"].model != subs["scout_agent"].model


async def test_offline_golden_dataset_passes() -> None:
    results = await run_suite(mode="offline")
    report = build_report(
        results,
        dataset_name="fantasy_football_war_room_golden_v1",
        mode="offline",
        threshold=1.0,
    )
    assert report["total_cases"] >= 10
    failed = [(r["case_id"], r["failures"]) for r in report["results"] if not r["passed"]]
    assert report["overall_passed"], f"Golden eval failures: {failed}"
