"""Guardrails: roster-legality policy plugin, self-eval, and HITL approval gate."""

from agent.guardrails.hitl import (
    HITLDecision,
    HITLGate,
    PendingAction,
    check_tool_hitl,
    compute_payload_hash,
    format_confirmation_card,
    get_hitl_gate,
    reset_hitl_gate,
)
from agent.guardrails.policy_plugin import (
    PolicyResult,
    PolicyViolation,
    RosterPolicyPlugin,
    evaluate_trade_proposal_policy,
    evaluate_waiver_claim_policy,
    roster_agent_before_tool_guard,
    self_evaluate_response,
)

__all__ = [
    "HITLDecision",
    "HITLGate",
    "PendingAction",
    "PolicyResult",
    "PolicyViolation",
    "RosterPolicyPlugin",
    "check_tool_hitl",
    "compute_payload_hash",
    "evaluate_trade_proposal_policy",
    "evaluate_waiver_claim_policy",
    "format_confirmation_card",
    "get_hitl_gate",
    "reset_hitl_gate",
    "roster_agent_before_tool_guard",
    "self_evaluate_response",
]
