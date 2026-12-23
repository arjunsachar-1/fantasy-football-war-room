"""Root Coordinator agent, ADK ``App``, and CLI/programmatic runner entrypoint.

Exposes:
- ``root_agent``: ``war_room_coordinator`` (fast tier, default
  ``gemini-3.5-flash-lite``) delegating to ``scout_agent`` (fast tier),
  ``trade_agent`` (reasoning tier, default ``gemini-3.8-flash``), and
  ``roster_agent`` (fast tier + HITL).
- ``app``: ADK :class:`~google.adk.apps.App` named ``"agent"`` (matching the
  package directory for ``adk web`` / ``adk run``) wired with
  :class:`TracingPlugin`, :class:`RosterPolicyPlugin`,
  :class:`MemoryConsolidationPlugin`, and ``EventsCompactionConfig``.
- :class:`WarRoomRunner` and :func:`main` for scripted and interactive runs,
  including explicit human-only ``approve <action_id>`` / ``reject <action_id>``
  HITL commands.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Sequence
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import BaseSessionService
from google.genai import types

from agent.guardrails.hitl import HITLGate, format_confirmation_card, get_hitl_gate
from agent.guardrails.policy_plugin import RosterPolicyPlugin
from agent.memory.async_memory import AsyncMemoryConsolidator, MemoryConsolidationPlugin
from agent.memory.compaction import build_adk_compaction_config
from agent.memory.session_store import (
    SQLiteSessionStore,
    create_adk_session_service,
    get_session_store,
)
from agent.observability.logger import configure_logging, get_logger
from agent.observability.pii_redactor import redact_text
from agent.observability.tracing import TracingPlugin, configure_tracing, query_span
from agent.prompts import COORDINATOR_INSTRUCTION, WAR_ROOM_CONSTITUTION
from agent.sub_agents import roster_agent, scout_agent, trade_agent
from agent.tools.league_tools import submit_waiver_claim
from agent.tools.trade_tools import submit_trade_proposal
from infra.secrets import bootstrap_environment

# Bootstrap environment (Secret Manager with local .env fallback; safe offline).
runtime_config = bootstrap_environment()
configure_tracing()

_logger = get_logger("coordinator")

APP_NAME = "agent"
# Strategic model routing: fast/low-cost tier for coordination & routing
# (override via WAR_ROOM_FAST_MODEL; trade_agent uses WAR_ROOM_REASONING_MODEL).
COORDINATOR_MODEL = os.getenv("WAR_ROOM_FAST_MODEL", "").strip() or "gemini-3.5-flash-lite"

_APPROVE_CMD_RE = re.compile(r"(?i)^\s*approve\s+(hitl_[0-9a-f]{6,16})(?:\s+(.+))?\s*$")
_REJECT_CMD_RE = re.compile(r"(?i)^\s*reject\s+(hitl_[0-9a-f]{6,16})(?:\s+(.+))?\s*$")

root_agent = LlmAgent(
    name="war_room_coordinator",
    model=COORDINATOR_MODEL,
    description=(
        "Root coordinator for the Fantasy Football Waiver Wire & Trade War Room. "
        "Routes requests across scout_agent (fast tier), trade_agent (reasoning tier), "
        "and roster_agent (fast tier + HITL approval gate)."
    ),
    global_instruction=WAR_ROOM_CONSTITUTION,
    instruction=COORDINATOR_INSTRUCTION,
    sub_agents=[scout_agent, trade_agent, roster_agent],
)

tracing_plugin = TracingPlugin()
policy_plugin = RosterPolicyPlugin()
memory_plugin = MemoryConsolidationPlugin(root_agent_name=root_agent.name)

app = App(
    name=APP_NAME,
    root_agent=root_agent,
    plugins=[tracing_plugin, policy_plugin, memory_plugin],
    events_compaction_config=build_adk_compaction_config(
        compaction_interval=6,
        overlap_size=2,
        use_llm=False,
    ),
)


def _has_llm_credentials() -> bool:
    if os.getenv("GOOGLE_API_KEY", "").strip():
        return True
    return os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "").strip().lower() in {"1", "true", "yes"}


class WarRoomRunner:
    """High-level async runner integrating ADK, SQLite memory, tracing, and HITL commands."""

    def __init__(
        self,
        *,
        session_service: BaseSessionService | None = None,
        session_store: SQLiteSessionStore | None = None,
        hitl_gate: HITLGate | None = None,
        in_memory: bool = False,
        adk_app: App | None = None,
    ) -> None:
        self.session_store = (
            session_store
            if session_store is not None
            else (SQLiteSessionStore(":memory:") if in_memory else get_session_store())
        )
        self.session_service = session_service or create_adk_session_service(in_memory=in_memory)
        self.hitl_gate = hitl_gate or get_hitl_gate()

        if adk_app is not None:
            self.app = adk_app
            self._tracing_plugin = next(
                (p for p in (adk_app.plugins or []) if isinstance(p, TracingPlugin)),
                None,
            )
            self._memory_plugin = next(
                (p for p in (adk_app.plugins or []) if isinstance(p, MemoryConsolidationPlugin)),
                None,
            )
        elif session_store is not None or in_memory:
            # Isolate memory plugin to the caller-supplied / in-memory store.
            self._tracing_plugin = TracingPlugin()
            self._memory_plugin = MemoryConsolidationPlugin(
                AsyncMemoryConsolidator(store=self.session_store),
                root_agent_name=root_agent.name,
            )
            self.app = App(
                name=APP_NAME,
                root_agent=root_agent,
                plugins=[self._tracing_plugin, RosterPolicyPlugin(), self._memory_plugin],
                events_compaction_config=build_adk_compaction_config(
                    compaction_interval=6,
                    overlap_size=2,
                    use_llm=False,
                ),
            )
        else:
            self.app = app
            self._tracing_plugin = tracing_plugin
            self._memory_plugin = memory_plugin

        self.runner = Runner(
            app=self.app,
            session_service=self.session_service,
            auto_create_session=True,
        )

    def approve_and_execute(
        self,
        action_id: str,
        *,
        reason: str = "Approved by human user.",
        user_id: str = "manager_01",
        session_id: str = "default_session",
    ) -> dict[str, Any]:
        """Approve a pending HITL action as a human and execute its exact bound payload."""
        action = self.hitl_gate.get_action(action_id)
        if action is None:
            return {
                "status": "error",
                "error_code": "ACTION_NOT_FOUND",
                "error_message": f"No HITL action found with ID '{action_id}'.",
                "recovery_hint": "Type `pending` to view active actions awaiting approval.",
            }
        try:
            token = self.hitl_gate.approve(action_id, reason=reason)
        except (KeyError, ValueError) as exc:
            return {
                "status": "error",
                "error_code": "ACTION_NOT_APPROVABLE",
                "error_message": str(exc),
                "recovery_hint": "Type `pending` to check currently pending actions.",
            }

        payload = dict(action.payload)
        if action.action_type == "waiver_claim":
            result = submit_waiver_claim(**payload, approval_token=token)
        elif action.action_type == "trade_proposal":
            result = submit_trade_proposal(**payload, approval_token=token)
        else:
            return {
                "status": "error",
                "error_code": "UNKNOWN_ACTION_TYPE",
                "error_message": f"Unsupported action type '{action.action_type}'.",
                "recovery_hint": "Submit a waiver claim or trade proposal instead.",
            }

        self.session_store.add_memory_note(
            user_id,
            f"Human approved {action_id} ({action.action_type}) -> status={result.get('status')}: "
            f"{result.get('summary', result.get('error_message', ''))}",
            category="transaction",
            session_id=session_id,
        )
        return result

    def reject_action(
        self,
        action_id: str,
        *,
        reason: str = "Rejected by human user.",
        user_id: str = "manager_01",
        session_id: str = "default_session",
    ) -> dict[str, Any]:
        """Reject a pending HITL action without modifying roster or FAAB state."""
        try:
            action = self.hitl_gate.reject(action_id, reason=reason)
        except (KeyError, ValueError) as exc:
            return {
                "status": "error",
                "error_code": "ACTION_NOT_REJECTABLE",
                "error_message": str(exc),
                "recovery_hint": "Type `pending` to check currently pending actions.",
            }
        self.session_store.add_memory_note(
            user_id,
            f"Human rejected {action_id} ({action.action_type}): {action.summary} ({reason})",
            category="transaction",
            session_id=session_id,
        )
        return {
            "status": "rejected",
            "action_id": action.action_id,
            "summary": f"Cancelled {action.action_id}: {action.summary}. No changes were made.",
        }

    def _handle_control_command(
        self,
        message: str,
        *,
        user_id: str,
        session_id: str,
    ) -> str | None:
        stripped = message.strip()
        lowered = stripped.lower()

        if lowered == "pending":
            actions = self.hitl_gate.list_actions(status="pending")
            if not actions:
                return "No pending HITL actions awaiting approval."
            return "\n\n".join(format_confirmation_card(a) for a in actions)

        if lowered in {"prefs", "memory"}:
            return self.session_store.build_user_context_block(user_id, session_id=session_id)

        m_approve = _APPROVE_CMD_RE.match(stripped)
        if m_approve:
            action_id = m_approve.group(1)
            reason = (m_approve.group(2) or "Approved by human user.").strip()
            res = self.approve_and_execute(
                action_id,
                reason=reason,
                user_id=user_id,
                session_id=session_id,
            )
            if res.get("status") == "submitted":
                tx_id = res.get("claim_id") or res.get("proposal_id")
                extra = (
                    f" | FAAB remaining: ${res['faab_remaining_after']}"
                    if res.get("faab_remaining_after") is not None
                    else ""
                )
                return f"Approved and submitted ({tx_id}{extra}).\n{res.get('summary', '')}"
            return (
                f"Could not execute {action_id}: {res.get('error_message', res.get('summary'))}\n"
                f"Hint: {res.get('recovery_hint', 'Check `pending`.')}"
            )

        m_reject = _REJECT_CMD_RE.match(stripped)
        if m_reject:
            action_id = m_reject.group(1)
            reason = (m_reject.group(2) or "Rejected by human user.").strip()
            res = self.reject_action(
                action_id,
                reason=reason,
                user_id=user_id,
                session_id=session_id,
            )
            if res.get("status") == "rejected":
                return str(res["summary"])
            return (
                f"Could not reject {action_id}: {res.get('error_message')}\n"
                f"Hint: {res.get('recovery_hint', 'Check `pending`.')}"
            )

        return None

    async def run_turn(
        self,
        message: str,
        *,
        user_id: str = "manager_01",
        session_id: str = "default_session",
    ) -> str:
        """Execute one user turn (or human HITL control command) and return the reply."""
        with query_span(message, session_id=session_id, user_id=user_id) as q_span:
            async with _logger.aoperation(
                "run_turn",
                actor="war_room_runner",
                inputs={"query_preview": message[:200], "user_id": user_id},
                session_id=session_id,
            ) as op:
                control_reply = self._handle_control_command(
                    message,
                    user_id=user_id,
                    session_id=session_id,
                )
                if control_reply is not None:
                    op.outputs = {"handled_by": "human_control_command"}
                    return redact_text(control_reply)

                if not _has_llm_credentials():
                    msg = (
                        "GOOGLE_API_KEY is not configured (and GOOGLE_GENAI_USE_VERTEXAI is false). "
                        "Copy `.env.example` to `.env`, set `GOOGLE_API_KEY` (or enable "
                        "`USE_SECRET_MANAGER=true` with `GOOGLE_CLOUD_PROJECT`), and retry."
                    )
                    op.status = "error"
                    op.error_message = "Missing LLM credentials."
                    op.recovery_hint = "Set GOOGLE_API_KEY in .env or configure Secret Manager."
                    return msg

                if self._tracing_plugin is not None:
                    self._tracing_plugin.bind_query_span(session_id, q_span)

                final_chunks: list[str] = []
                last_author: str | None = None
                try:
                    content = types.Content(role="user", parts=[types.Part(text=message)])
                    async for event in self.runner.run_async(
                        user_id=user_id,
                        session_id=session_id,
                        new_message=content,
                    ):
                        if event.is_final_response() and event.content and event.content.parts:
                            texts = [
                                p.text
                                for p in event.content.parts
                                if getattr(p, "text", None)
                            ]
                            if texts:
                                final_chunks = texts
                                last_author = event.author
                finally:
                    if self._tracing_plugin is not None:
                        self._tracing_plugin.unbind_query_span(session_id)

                reply = redact_text("".join(final_chunks).strip())
                op.outputs = {"final_author": last_author, "reply_length": len(reply)}
                return reply or "(No text response returned.)"

    async def flush_memory(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        """Await any in-flight background memory consolidation tasks."""
        if self._memory_plugin is not None:
            return await self._memory_plugin.consolidator.flush(timeout=timeout)
        return []

    async def close(self) -> None:
        """Flush background tasks and cleanly close the ADK runner."""
        await self.flush_memory(timeout=5.0)
        await self.runner.close()


def build_runner(*, in_memory: bool = False) -> WarRoomRunner:
    """Factory returning a configured :class:`WarRoomRunner`."""
    return WarRoomRunner(in_memory=in_memory)


async def _async_main(args: argparse.Namespace) -> int:
    if args.log_level:
        configure_logging(level=args.log_level)
    if args.otel_exporter:
        configure_tracing(exporter=args.otel_exporter, force=True)

    war_room = WarRoomRunner(in_memory=args.in_memory)
    try:
        if args.query:
            reply = await war_room.run_turn(
                args.query,
                user_id=args.user_id,
                session_id=args.session_id,
            )
            print(reply)
            return 0

        print(
            "Fantasy Football Waiver Wire & Trade War Room "
            f"(DATA_MODE={os.getenv('DATA_MODE', 'mock')})\n"
            "Commands: `pending`, `approve <action_id>`, `reject <action_id>`, "
            "`prefs`, `exit`\n"
        )
        while True:
            try:
                user_input = input("war-room> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not user_input:
                continue
            if user_input.lower() in {"exit", "quit"}:
                break
            reply = await war_room.run_turn(
                user_input,
                user_id=args.user_id,
                session_id=args.session_id,
            )
            print(f"\n{reply}\n")
        return 0
    finally:
        await war_room.close()


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for ``war-room`` / ``python -m agent.agent``."""
    parser = argparse.ArgumentParser(
        description="Fantasy Football Waiver Wire & Trade War Room (ADK-Python)."
    )
    parser.add_argument("--query", "-q", help="Run a single query and exit.")
    parser.add_argument("--user-id", default="manager_01", help="User/manager ID for memory.")
    parser.add_argument("--session-id", default="default_session", help="Session ID.")
    parser.add_argument(
        "--in-memory",
        action="store_true",
        help="Use ephemeral in-memory session and preference stores.",
    )
    parser.add_argument(
        "--otel-exporter",
        choices=["none", "memory", "console", "otlp"],
        help="Override OTEL_EXPORTER for this run.",
    )
    parser.add_argument("--log-level", help="Override LOG_LEVEL (e.g., INFO, WARNING, DEBUG).")
    args = parser.parse_args(argv)
    sys.exit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()
