"""OpenTelemetry tracing linking user queries -> sub-agents -> tools.

All span attributes are PII-redacted before attachment. Supports ``none``,
``memory`` (for tests/evals), ``console``, and optional ``otlp`` exporters via
the ``OTEL_EXPORTER`` environment variable.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from google.adk.agents.base_agent import BaseAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.plugins import BasePlugin
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Span, Status, StatusCode, Tracer

from agent.observability.logger import get_logger
from agent.observability.pii_redactor import redact_data, redact_text

_logger = get_logger("tracing")
_lock = threading.RLock()
_provider: TracerProvider | None = None
_memory_exporter: InMemorySpanExporter | None = None
_global_provider_set = False


def _sanitize_attr_value(value: Any) -> str | bool | int | float:
    redacted = redact_data(value)
    if isinstance(redacted, (bool, int, float)):
        return redacted
    if isinstance(redacted, str):
        return redacted[:2000]
    try:
        return json.dumps(redacted, default=str, ensure_ascii=False)[:2000]
    except Exception:
        return redact_text(str(redacted))[:2000]


def set_span_attributes(span: Span, attributes: dict[str, Any] | None) -> None:
    """Attach PII-redacted, OpenTelemetry-safe attributes to ``span``."""
    if not attributes or not span.is_recording():
        return
    for key, val in attributes.items():
        if val is None:
            continue
        span.set_attribute(key, _sanitize_attr_value(val))


def configure_tracing(
    *,
    service_name: str | None = None,
    exporter: str | None = None,
    endpoint: str | None = None,
    force: bool = False,
) -> TracerProvider:
    """Initialize and return the OpenTelemetry :class:`TracerProvider`.

    Args:
        service_name: Logical service name (defaults to ``OTEL_SERVICE_NAME``).
        exporter: One of ``none``, ``memory``, ``console``, ``otlp``
            (defaults to ``OTEL_EXPORTER`` or ``none``).
        endpoint: Optional OTLP HTTP endpoint when ``exporter="otlp"``.
        force: Replace the existing module-level provider (useful in tests).
    """
    global _provider, _memory_exporter, _global_provider_set

    with _lock:
        if _provider is not None and not force:
            return _provider

        svc = service_name or os.getenv("OTEL_SERVICE_NAME", "fantasy-football-war-room")
        mode = (exporter or os.getenv("OTEL_EXPORTER", "none")).strip().lower()
        resource = Resource.create({SERVICE_NAME: svc, "war_room.component": "multi-agent"})
        provider = TracerProvider(resource=resource)
        _memory_exporter = None

        if mode == "memory":
            _memory_exporter = InMemorySpanExporter()
            provider.add_span_processor(SimpleSpanProcessor(_memory_exporter))
        elif mode == "console":
            provider.add_span_processor(
                SimpleSpanProcessor(ConsoleSpanExporter(out=sys.stderr))
            )
        elif mode == "otlp":
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                otlp_endpoint = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or None
                otlp_exporter = (
                    OTLPSpanExporter(endpoint=otlp_endpoint)
                    if otlp_endpoint
                    else OTLPSpanExporter()
                )
                provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
            except ImportError:
                _logger.warning(
                    "OTLP exporter requested but opentelemetry-exporter-otlp-proto-http "
                    "is not installed; continuing without remote span export.",
                    recovery_hint="Install optional dependency: pip install '.[otlp]'",
                )
        elif mode != "none":
            _logger.warning(
                "Unknown OTEL_EXPORTER value; defaulting to 'none'.",
                requested_exporter=mode,
            )

        _provider = provider
        if not _global_provider_set:
            current_global = trace.get_tracer_provider()
            if not isinstance(current_global, TracerProvider):
                trace.set_tracer_provider(provider)
            _global_provider_set = True

        return _provider


def get_tracer(name: str = "fantasy_football_war_room") -> Tracer:
    """Return a tracer backed by the configured :class:`TracerProvider`."""
    provider = _provider if _provider is not None else configure_tracing()
    return provider.get_tracer(name)


def get_in_memory_exporter() -> InMemorySpanExporter | None:
    """Return the active :class:`InMemorySpanExporter`, if ``exporter='memory'``."""
    return _memory_exporter


def get_recorded_spans() -> tuple[ReadableSpan, ...]:
    """Return finished spans captured by the in-memory exporter (empty otherwise)."""
    if _memory_exporter is None:
        return ()
    return _memory_exporter.get_finished_spans()


def clear_recorded_spans() -> None:
    """Clear spans buffered by the in-memory exporter."""
    if _memory_exporter is not None:
        _memory_exporter.clear()


def get_current_trace_context() -> dict[str, str | None]:
    """Return the current hex ``trace_id`` and ``span_id`` (or ``None`` if inactive)."""
    span = trace.get_current_span()
    ctx = span.get_span_context() if span is not None else None
    if ctx is not None and ctx.is_valid:
        return {"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"}
    return {"trace_id": None, "span_id": None}


@contextmanager
def start_span(
    name: str,
    *,
    kind_label: str = "internal",
    attributes: dict[str, Any] | None = None,
    parent_context: Context | None = None,
) -> Iterator[Span]:
    """Start a PII-redacted OpenTelemetry span as the current span."""
    tracer = get_tracer()
    with tracer.start_as_current_span(name, context=parent_context) as span:
        set_span_attributes(span, {"war_room.span_kind": kind_label, **(attributes or {})})
        try:
            yield span
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, redact_text(f"{type(exc).__name__}: {exc}")))
            raise
        else:
            if span.is_recording():
                span.set_status(Status(StatusCode.OK))


@contextmanager
def query_span(
    query_text: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> Iterator[Span]:
    """Root span representing a single user query turn."""
    attrs: dict[str, Any] = {
        "war_room.query.preview": redact_text(query_text)[:300],
        "war_room.query.length": len(query_text),
        "war_room.session_id": session_id,
        "war_room.user_id": user_id,
        **(attributes or {}),
    }
    with start_span("war_room.query", kind_label="query", attributes=attrs) as span:
        yield span


@contextmanager
def agent_span(
    agent_name: str,
    *,
    model: str | None = None,
    invocation_id: str | None = None,
    attributes: dict[str, Any] | None = None,
    parent_context: Context | None = None,
) -> Iterator[Span]:
    """Span representing coordinator or sub-agent execution."""
    attrs: dict[str, Any] = {
        "war_room.agent.name": agent_name,
        "war_room.agent.model": model,
        "war_room.invocation_id": invocation_id,
        **(attributes or {}),
    }
    with start_span(
        f"agent.{agent_name}",
        kind_label="agent",
        attributes=attrs,
        parent_context=parent_context,
    ) as span:
        yield span


@contextmanager
def tool_span(
    tool_name: str,
    *,
    actor: str | None = None,
    inputs: dict[str, Any] | None = None,
    attributes: dict[str, Any] | None = None,
    parent_context: Context | None = None,
) -> Iterator[Span]:
    """Span representing a single tool invocation."""
    attrs: dict[str, Any] = {
        "war_room.tool.name": tool_name,
        "war_room.tool.actor": actor,
        "war_room.tool.inputs": inputs,
        **(attributes or {}),
    }
    with start_span(
        f"tool.{tool_name}",
        kind_label="tool",
        attributes=attrs,
        parent_context=parent_context,
    ) as span:
        yield span


class TracingPlugin(BasePlugin):
    """ADK plugin that emits linked ``query -> agent -> tool`` OpenTelemetry spans.

    Uses explicit parent ``Context`` tracking per ``invocation_id`` rather than
    retaining ``contextvars`` tokens across async generator yields, preventing
    cross-task ``Token was created in a different Context`` errors.
    """

    def __init__(self, name: str = "war_room_tracing") -> None:
        super().__init__(name=name)
        self._lock = threading.RLock()
        self._session_query_spans: dict[str, Span] = {}
        self._agent_stacks: dict[str, list[tuple[str, Span]]] = {}
        self._tool_spans: dict[str, Span] = {}

    def bind_query_span(self, session_id: str, span: Span) -> None:
        """Associate an active root ``query_span`` with ``session_id``."""
        with self._lock:
            self._session_query_spans[session_id] = span

    def unbind_query_span(self, session_id: str) -> None:
        """Remove a finished root ``query_span`` association."""
        with self._lock:
            self._session_query_spans.pop(session_id, None)

    def _resolve_parent_context(
        self,
        invocation_id: str | None,
        session_id: str | None,
    ) -> Context | None:
        with self._lock:
            if invocation_id and self._agent_stacks.get(invocation_id):
                return trace.set_span_in_context(self._agent_stacks[invocation_id][-1][1])
            if session_id and session_id in self._session_query_spans:
                return trace.set_span_in_context(self._session_query_spans[session_id])
        current = trace.get_current_span()
        if current is not None and current.get_span_context().is_valid:
            return trace.set_span_in_context(current)
        return None

    async def before_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        inv_id = getattr(callback_context, "invocation_id", None) or "default"
        session = getattr(callback_context, "session", None)
        session_id = getattr(session, "id", None)
        parent_ctx = self._resolve_parent_context(inv_id, session_id)
        model = getattr(agent, "model", None)
        span = get_tracer().start_span(f"agent.{agent.name}", context=parent_ctx)
        set_span_attributes(
            span,
            {
                "war_room.span_kind": "agent",
                "war_room.agent.name": agent.name,
                "war_room.agent.model": str(model) if model is not None else None,
                "war_room.invocation_id": inv_id,
                "war_room.session_id": session_id,
            },
        )
        with self._lock:
            self._agent_stacks.setdefault(inv_id, []).append((agent.name, span))
        return None

    async def after_agent_callback(
        self,
        *,
        agent: BaseAgent,
        callback_context: CallbackContext,
    ) -> types.Content | None:
        inv_id = getattr(callback_context, "invocation_id", None) or "default"
        span: Span | None = None
        with self._lock:
            stack = self._agent_stacks.get(inv_id, [])
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == agent.name:
                    _, span = stack.pop(idx)
                    break
            if not stack:
                self._agent_stacks.pop(inv_id, None)
        if span is not None:
            span.set_status(Status(StatusCode.OK))
            span.end()
        # Close any tool spans left open if a before_tool_callback short-circuited execution.
        with self._lock:
            if inv_id not in self._agent_stacks:
                orphan_keys = [k for k in self._tool_spans if k.startswith(f"{inv_id}:")]
                orphans = [self._tool_spans.pop(k) for k in orphan_keys]
            else:
                orphans = []
        for orphan in orphans:
            set_span_attributes(orphan, {"war_room.tool.status": "short_circuited"})
            orphan.set_status(Status(StatusCode.OK))
            orphan.end()
        return None

    def _tool_key(self, tool: BaseTool, tool_context: ToolContext) -> str:
        fc_id = getattr(tool_context, "function_call_id", None)
        inv_id = getattr(tool_context, "invocation_id", None) or "default"
        return f"{inv_id}:{fc_id or tool.name}"

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        inv_id = getattr(tool_context, "invocation_id", None) or "default"
        session = getattr(tool_context, "session", None)
        session_id = getattr(session, "id", None)
        parent_ctx = self._resolve_parent_context(inv_id, session_id)
        span = get_tracer().start_span(f"adk.tool.{tool.name}", context=parent_ctx)
        set_span_attributes(
            span,
            {
                "war_room.span_kind": "tool",
                "war_room.tool.name": tool.name,
                "war_room.agent.name": getattr(tool_context, "agent_name", None),
                "war_room.tool.inputs": tool_args,
                "war_room.invocation_id": inv_id,
            },
        )
        with self._lock:
            self._tool_spans[self._tool_key(tool, tool_context)] = span
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._lock:
            span = self._tool_spans.pop(self._tool_key(tool, tool_context), None)
        if span is not None:
            status_val = result.get("status", "ok") if isinstance(result, dict) else "ok"
            set_span_attributes(span, {"war_room.tool.status": status_val})
            if status_val == "error":
                span.set_status(
                    Status(
                        StatusCode.ERROR,
                        redact_text(str(result.get("error_message", "tool error"))),
                    )
                )
            else:
                span.set_status(Status(StatusCode.OK))
            span.end()
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        with self._lock:
            span = self._tool_spans.pop(self._tool_key(tool, tool_context), None)
        if span is not None:
            span.record_exception(error)
            span.set_status(
                Status(StatusCode.ERROR, redact_text(f"{type(error).__name__}: {error}"))
            )
            span.end()
        return None
