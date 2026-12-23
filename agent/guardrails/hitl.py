"""Explicit Human-in-the-Loop (HITL) approval gate for state-changing actions.

Design guarantees:
- **No LLM self-approval:** ``request_approval`` returns only a public
  ``action_id`` (e.g., ``hitl_a1b2c3d4``) in ``pending`` state. It never hands a
  bypass token to the model.
- **Payload-bound:** Approvals are tied to the SHA-256 hash of the canonical
  action payload; modifying a drop player, FAAB bid, or trade piece invalidates
  the approval and creates a fresh ``pending`` action.
- **Single-use & expiring:** ``approve(action_id)`` returns a one-time
  ``tok_...`` token (only its SHA-256 digest is stored, and ``tok_...`` is
  scrubbed by ``pii_redactor``). Consuming an approval atomically transitions it
  to ``executed``.
- **ADK-native compatibility:** Also honors ``tool_context.tool_confirmation``
  and can invoke ``tool_context.request_confirmation(...)`` when
  ``ADK_NATIVE_CONFIRMATION=true``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from google.adk.tools.tool_context import ToolContext
from pydantic import Field

from agent.observability.logger import get_logger
from agent.tools.schemas import StrictModel

_logger = get_logger("guardrails.hitl")

ActionType = Literal["waiver_claim", "trade_proposal"]
PendingStatus = Literal["pending", "approved", "rejected", "executed", "expired"]
DecisionStatus = Literal["approved", "pending_approval", "rejected"]


def compute_payload_hash(action_type: str, payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest for ``(action_type, payload)``."""
    canonical = json.dumps(
        {"action_type": action_type, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_truthy(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class PendingAction(StrictModel):
    """Tracked state-changing action awaiting or following human review."""

    action_id: str
    action_type: ActionType
    actor: str = "roster_agent"
    session_id: str | None = None
    user_id: str | None = None
    summary: str
    payload: dict[str, Any]
    payload_hash: str
    warnings: list[str] = Field(default_factory=list)
    status: PendingStatus = "pending"
    created_at: str
    expires_at: str
    decided_at: str | None = None
    decision_reason: str | None = None
    approval_token_hash: str | None = Field(default=None, repr=False)


class HITLDecision(StrictModel):
    """Result returned by :func:`check_tool_hitl`."""

    status: DecisionStatus
    action_id: str | None = None
    confirmation_prompt: str | None = None
    reason: str | None = None


def format_confirmation_card(action: PendingAction) -> str:
    """Render a clear, human-readable confirmation prompt for ``action``."""
    lines = [
        "=== HUMAN APPROVAL REQUIRED ===",
        f"Action ID : {action.action_id}",
        f"Type      : {action.action_type}",
        f"Proposal  : {action.summary}",
        f"Expires   : {action.expires_at}",
    ]
    if action.warnings:
        lines.append("Warnings  :")
        for w in action.warnings:
            lines.append(f"  - {w}")
    lines.append(
        f"To proceed, reply: `approve {action.action_id}` | "
        f"To cancel, reply: `reject {action.action_id}`"
    )
    lines.append("No roster or FAAB changes have been made yet.")
    return "\n".join(lines)


class HITLGate:
    """Thread-safe in-process registry for human-in-the-loop approvals."""

    def __init__(self, *, ttl_seconds: int | None = None) -> None:
        env_ttl = int(os.getenv("HITL_TTL_SECONDS", "900"))
        self.ttl_seconds = max(10, ttl_seconds if ttl_seconds is not None else env_ttl)
        self._lock = threading.RLock()
        self._actions: dict[str, PendingAction] = {}

    def _refresh_expiry(self, action: PendingAction, now: datetime) -> None:
        if action.status in ("pending", "approved"):
            expires = datetime.fromisoformat(action.expires_at)
            if now >= expires:
                action.status = "expired"
                action.decision_reason = "Approval window expired."

    def request_approval(
        self,
        action_type: ActionType,
        *,
        payload: dict[str, Any],
        summary: str,
        warnings: list[str] | None = None,
        actor: str = "roster_agent",
        session_id: str | None = None,
        user_id: str | None = None,
    ) -> PendingAction:
        """Create (or reuse an identical still-pending) :class:`PendingAction`."""
        now = datetime.now(UTC)
        p_hash = compute_payload_hash(action_type, payload)
        with self._lock:
            for existing in self._actions.values():
                self._refresh_expiry(existing, now)
                if (
                    existing.status == "pending"
                    and existing.action_type == action_type
                    and existing.payload_hash == p_hash
                    and existing.session_id == session_id
                ):
                    return existing.model_copy(deep=True)

            action_id = f"hitl_{uuid.uuid4().hex[:8]}"
            action = PendingAction(
                action_id=action_id,
                action_type=action_type,
                actor=actor,
                session_id=session_id,
                user_id=user_id,
                summary=summary,
                payload=dict(payload),
                payload_hash=p_hash,
                warnings=list(warnings or []),
                status="pending",
                created_at=now.isoformat(),
                expires_at=(now + timedelta(seconds=self.ttl_seconds)).isoformat(),
            )
            self._actions[action_id] = action
            _logger.log_policy_decision(
                "hitl_gate",
                decision="pending_approval",
                actor=actor,
                reason=f"Paused {action_type} awaiting explicit human approval.",
                details={"action_id": action_id, "summary": summary},
                session_id=session_id,
            )
            return action.model_copy(deep=True)

    def get_action(self, action_id: str) -> PendingAction | None:
        """Return a copy of ``action_id``, updating expiry status first."""
        now = datetime.now(UTC)
        with self._lock:
            action = self._actions.get(action_id)
            if action is None:
                return None
            self._refresh_expiry(action, now)
            return action.model_copy(deep=True)

    def list_actions(
        self,
        *,
        status: PendingStatus | None = None,
        session_id: str | None = None,
    ) -> list[PendingAction]:
        """List tracked actions, optionally filtered by ``status`` and ``session_id``."""
        now = datetime.now(UTC)
        with self._lock:
            out: list[PendingAction] = []
            for action in self._actions.values():
                self._refresh_expiry(action, now)
                if status is not None and action.status != status:
                    continue
                if session_id is not None and action.session_id != session_id:
                    continue
                out.append(action.model_copy(deep=True))
            return out

    def approve(self, action_id: str, *, reason: str = "Approved by human user.") -> str:
        """Mark a ``pending`` action as ``approved`` and return a one-time approval token."""
        now = datetime.now(UTC)
        with self._lock:
            action = self._actions.get(action_id)
            if action is None:
                raise KeyError(f"Unknown HITL action_id: '{action_id}'.")
            self._refresh_expiry(action, now)
            if action.status != "pending":
                raise ValueError(
                    f"Cannot approve action '{action_id}' because its status is '{action.status}'."
                )
            token = f"tok_{secrets.token_urlsafe(18)}"
            action.status = "approved"
            action.decided_at = now.isoformat()
            action.decision_reason = reason
            action.approval_token_hash = _hash_token(token)
            _logger.log_policy_decision(
                "hitl_gate",
                decision="approved",
                actor="human_user",
                reason=reason,
                details={"action_id": action_id, "action_type": action.action_type},
                session_id=action.session_id,
            )
            return token

    def reject(
        self,
        action_id: str,
        *,
        reason: str = "Rejected by human user.",
    ) -> PendingAction:
        """Mark a ``pending`` (or unconsumed ``approved``) action as ``rejected``."""
        now = datetime.now(UTC)
        with self._lock:
            action = self._actions.get(action_id)
            if action is None:
                raise KeyError(f"Unknown HITL action_id: '{action_id}'.")
            self._refresh_expiry(action, now)
            if action.status not in ("pending", "approved"):
                raise ValueError(
                    f"Cannot reject action '{action_id}' because its status is '{action.status}'."
                )
            action.status = "rejected"
            action.decided_at = now.isoformat()
            action.decision_reason = reason
            action.approval_token_hash = None
            _logger.log_policy_decision(
                "hitl_gate",
                decision="rejected",
                actor="human_user",
                reason=reason,
                details={"action_id": action_id, "action_type": action.action_type},
                session_id=action.session_id,
            )
            return action.model_copy(deep=True)

    def evaluate_and_consume(
        self,
        action_type: ActionType,
        *,
        payload: dict[str, Any],
        summary: str,
        warnings: list[str] | None = None,
        approval_token: str | None = None,
        actor: str = "roster_agent",
        session_id: str | None = None,
        user_id: str | None = None,
    ) -> HITLDecision:
        """Consume a matching human approval, or create/return a ``pending_approval``."""
        now = datetime.now(UTC)
        p_hash = compute_payload_hash(action_type, payload)
        token_clean = approval_token.strip() if isinstance(approval_token, str) else None
        token_digest = _hash_token(token_clean) if token_clean else None

        with self._lock:
            for action in self._actions.values():
                self._refresh_expiry(action, now)

            # 1. Explicit token (or already-decided action_id) provided.
            if token_clean:
                matched: PendingAction | None = None
                for action in self._actions.values():
                    if action.action_id == token_clean:
                        matched = action
                        break
                    if (
                        token_digest is not None
                        and action.approval_token_hash is not None
                        and hmac.compare_digest(action.approval_token_hash, token_digest)
                    ):
                        matched = action
                        break

                if matched is not None:
                    if matched.status == "rejected":
                        return HITLDecision(
                            status="rejected",
                            action_id=matched.action_id,
                            reason=matched.decision_reason or "Rejected by human user.",
                        )
                    if (
                        matched.status == "approved"
                        and matched.action_type == action_type
                        and matched.payload_hash == p_hash
                    ):
                        matched.status = "executed"
                        matched.approval_token_hash = None
                        _logger.log_policy_decision(
                            "hitl_gate",
                            decision="executed",
                            actor=actor,
                            reason="Consumed valid human approval.",
                            details={"action_id": matched.action_id, "action_type": action_type},
                            session_id=session_id,
                        )
                        return HITLDecision(
                            status="approved",
                            action_id=matched.action_id,
                            reason="Verified human approval consumed.",
                        )
                    if matched.status == "approved" and matched.payload_hash != p_hash:
                        _logger.log_policy_decision(
                            "hitl_gate",
                            decision="blocked",
                            actor=actor,
                            reason="Approval payload mismatch; requiring fresh human approval.",
                            details={"action_id": matched.action_id},
                            session_id=session_id,
                        )

            # 2. Check if the human already approved this exact payload in this session.
            for action in self._actions.values():
                if (
                    action.status == "approved"
                    and action.action_type == action_type
                    and action.payload_hash == p_hash
                    and action.session_id == session_id
                    and session_id is not None
                ):
                    action.status = "executed"
                    action.approval_token_hash = None
                    _logger.log_policy_decision(
                        "hitl_gate",
                        decision="executed",
                        actor=actor,
                        reason="Consumed session-bound human approval.",
                        details={"action_id": action.action_id, "action_type": action_type},
                        session_id=session_id,
                    )
                    return HITLDecision(
                        status="approved",
                        action_id=action.action_id,
                        reason="Verified session-bound human approval consumed.",
                    )

        # 3. Not yet approved -> pause and register a pending action.
        pending = self.request_approval(
            action_type,
            payload=payload,
            summary=summary,
            warnings=warnings,
            actor=actor,
            session_id=session_id,
            user_id=user_id,
        )
        return HITLDecision(
            status="pending_approval",
            action_id=pending.action_id,
            confirmation_prompt=format_confirmation_card(pending),
            reason="Explicit human approval is required before executing this action.",
        )

    def reset(self) -> None:
        """Clear all tracked HITL actions (useful in tests and evals)."""
        with self._lock:
            self._actions.clear()


_gate_lock = threading.RLock()
_default_gate: HITLGate | None = None


def get_hitl_gate() -> HITLGate:
    """Return the shared default :class:`HITLGate`."""
    global _default_gate
    with _gate_lock:
        if _default_gate is None:
            _default_gate = HITLGate()
        return _default_gate


def reset_hitl_gate() -> None:
    """Reset the shared default :class:`HITLGate`."""
    global _default_gate
    with _gate_lock:
        if _default_gate is not None:
            _default_gate.reset()


def check_tool_hitl(
    action_type: ActionType,
    *,
    payload: dict[str, Any],
    summary: str,
    warnings: list[str] | None = None,
    approval_token: str | None = None,
    tool_context: ToolContext | None = None,
    actor: str = "roster_agent",
    gate: HITLGate | None = None,
) -> HITLDecision:
    """Evaluate HITL approval for a state-changing tool call.

    Checks (in order):
    1. ``REQUIRE_HITL`` (defaults to ``true``; disabling logs a warning).
    2. ADK native ``tool_context.tool_confirmation`` if present.
    3. :class:`HITLGate` payload-bound, single-use human approval registry.
    """
    session = getattr(tool_context, "session", None) if tool_context is not None else None
    session_id = getattr(session, "id", None)
    user_id = (
        getattr(tool_context, "user_id", None)
        or getattr(session, "user_id", None)
        if tool_context is not None
        else None
    )

    if not _is_truthy(os.getenv("REQUIRE_HITL"), default=True):
        _logger.warning(
            "REQUIRE_HITL is disabled; bypassing human approval gate.",
            action_type=action_type,
            actor=actor,
        )
        return HITLDecision(status="approved", reason="REQUIRE_HITL=false override.")

    active_gate = gate or get_hitl_gate()

    # ADK-native tool confirmation path (e.g., adk web / resumable Runner).
    if tool_context is not None:
        tc = getattr(tool_context, "tool_confirmation", None)
        if tc is not None:
            if getattr(tc, "confirmed", False) is True:
                _logger.log_policy_decision(
                    "hitl_gate",
                    decision="approved",
                    actor="adk_tool_confirmation",
                    reason="Confirmed via ADK native tool_confirmation.",
                    details={"action_type": action_type, "summary": summary},
                    session_id=session_id,
                )
                return HITLDecision(
                    status="approved",
                    reason="Confirmed via ADK native tool confirmation.",
                )
            _logger.log_policy_decision(
                "hitl_gate",
                decision="rejected",
                actor="adk_tool_confirmation",
                reason="Rejected via ADK native tool_confirmation.",
                details={"action_type": action_type, "summary": summary},
                session_id=session_id,
            )
            return HITLDecision(
                status="rejected",
                reason="Rejected via ADK native tool confirmation.",
            )

    decision = active_gate.evaluate_and_consume(
        action_type,
        payload=payload,
        summary=summary,
        warnings=warnings,
        approval_token=approval_token,
        actor=actor,
        session_id=session_id,
        user_id=user_id,
    )

    if (
        decision.status == "pending_approval"
        and tool_context is not None
        and _is_truthy(os.getenv("ADK_NATIVE_CONFIRMATION"), default=False)
        and hasattr(tool_context, "request_confirmation")
    ):
        tool_context.request_confirmation(
            hint=decision.confirmation_prompt or summary,
            payload={
                "action_id": decision.action_id,
                "action_type": action_type,
                "summary": summary,
                "payload": payload,
                "warnings": list(warnings or []),
            },
        )

    return decision
