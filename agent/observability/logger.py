"""Structured JSON logger with intent-vs-outcome tracking and PII redaction.

Every emitted record is:
1. Scrubbed through :mod:`agent.observability.pii_redactor` before serialization.
2. Enriched with UTC ISO-8601 timestamps and active OpenTelemetry trace/span IDs.
3. Written as a single JSON line (defaulting to ``sys.stderr`` so CLI stdout stays clean).
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TextIO

from opentelemetry import trace

from agent.observability.pii_redactor import redact_data, redact_text

_RESERVED_RECORD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
    "message",
    "asctime",
    "structured_payload",
}
_HANDLER_MARKER = "_war_room_json_handler"


def _active_trace_ids() -> tuple[str | None, str | None]:
    span = trace.get_current_span()
    ctx = span.get_span_context() if span is not None else None
    if ctx is not None and ctx.is_valid:
        return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"
    return None, None


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line, PII-redacted JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = _active_trace_ids()
        raw_message = record.getMessage()
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(raw_message),
            "trace_id": trace_id,
            "span_id": span_id,
        }

        structured = getattr(record, "structured_payload", None)
        if isinstance(structured, dict):
            payload.update(redact_data(structured))

        for key, val in record.__dict__.items():
            if key not in _RESERVED_RECORD_ATTRS and not key.startswith("_"):
                payload[key] = redact_data(val)

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))

        return json.dumps(payload, default=str, ensure_ascii=False)


@dataclass
class OperationLogContext:
    """Mutable handle yielded by :meth:`WarRoomLogger.operation` / ``aoperation``."""

    correlation_id: str
    action: str
    actor: str
    status: str = "success"
    outputs: Any = None
    error_message: str | None = None
    recovery_hint: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class WarRoomLogger:
    """Structured JSON logger emphasizing explicit intent-before / outcome-after logs."""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    @property
    def raw_logger(self) -> logging.Logger:
        return self._logger

    def _emit(self, level: int, message: str, payload: dict[str, Any] | None = None) -> None:
        if not self._logger.isEnabledFor(level):
            return
        self._logger.log(level, message, extra={"structured_payload": payload or {}})

    def debug(self, message: str, **fields: Any) -> None:
        self._emit(logging.DEBUG, message, {"event_type": "log", **fields})

    def info(self, message: str, **fields: Any) -> None:
        self._emit(logging.INFO, message, {"event_type": "log", **fields})

    def warning(self, message: str, **fields: Any) -> None:
        self._emit(logging.WARNING, message, {"event_type": "log", **fields})

    def error(self, message: str, **fields: Any) -> None:
        self._emit(logging.ERROR, message, {"event_type": "log", **fields})

    def log_intent(
        self,
        action: str,
        *,
        actor: str,
        inputs: Any = None,
        rationale: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
        **extra: Any,
    ) -> str:
        """Log planned intent *before* executing an operation; returns ``correlation_id``."""
        cid = correlation_id or f"corr_{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "event_type": "intent",
            "phase": "before_execution",
            "correlation_id": cid,
            "action": action,
            "actor": actor,
            "inputs": inputs,
        }
        if rationale is not None:
            payload["rationale"] = rationale
        if session_id is not None:
            payload["session_id"] = session_id
        if extra:
            payload.update(extra)
        self._emit(logging.INFO, f"INTENT {actor}:{action}", payload)
        return cid

    def log_outcome(
        self,
        action: str,
        *,
        actor: str,
        status: str,
        correlation_id: str,
        outputs: Any = None,
        duration_ms: float | None = None,
        error_message: str | None = None,
        recovery_hint: str | None = None,
        session_id: str | None = None,
        **extra: Any,
    ) -> None:
        """Log observed outcome *after* executing an operation, paired via ``correlation_id``."""
        payload: dict[str, Any] = {
            "event_type": "outcome",
            "phase": "after_execution",
            "correlation_id": correlation_id,
            "action": action,
            "actor": actor,
            "status": status,
        }
        if duration_ms is not None:
            payload["duration_ms"] = round(duration_ms, 2)
        if outputs is not None:
            payload["outputs"] = outputs
        if error_message is not None:
            payload["error_message"] = error_message
        if recovery_hint is not None:
            payload["recovery_hint"] = recovery_hint
        if session_id is not None:
            payload["session_id"] = session_id
        if extra:
            payload.update(extra)

        level = logging.ERROR if status in {"error", "failed"} else (
            logging.WARNING if status in {"blocked_by_policy", "rejected"} else logging.INFO
        )
        self._emit(level, f"OUTCOME {actor}:{action} -> {status}", payload)

    def log_policy_decision(
        self,
        policy_name: str,
        *,
        decision: str,
        actor: str,
        reason: str,
        details: Any = None,
        correlation_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """Log a guardrail or HITL policy decision."""
        payload: dict[str, Any] = {
            "event_type": "policy_decision",
            "policy_name": policy_name,
            "decision": decision,
            "actor": actor,
            "reason": reason,
        }
        if details is not None:
            payload["details"] = details
        if correlation_id is not None:
            payload["correlation_id"] = correlation_id
        if session_id is not None:
            payload["session_id"] = session_id
        level = logging.WARNING if decision in {"block", "blocked", "rejected"} else logging.INFO
        self._emit(level, f"POLICY {policy_name} -> {decision}", payload)

    @contextmanager
    def operation(
        self,
        action: str,
        *,
        actor: str,
        inputs: Any = None,
        rationale: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
    ) -> Iterator[OperationLogContext]:
        """Context manager emitting paired intent and outcome records with timing."""
        cid = self.log_intent(
            action,
            actor=actor,
            inputs=inputs,
            rationale=rationale,
            session_id=session_id,
            correlation_id=correlation_id,
        )
        ctx = OperationLogContext(correlation_id=cid, action=action, actor=actor)
        start = time.perf_counter()
        try:
            yield ctx
        except Exception as exc:
            ctx.status = "error"
            ctx.error_message = ctx.error_message or f"{type(exc).__name__}: {exc}"
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self.log_outcome(
                action,
                actor=actor,
                status=ctx.status,
                correlation_id=cid,
                outputs=ctx.outputs,
                duration_ms=elapsed_ms,
                error_message=ctx.error_message,
                recovery_hint=ctx.recovery_hint,
                session_id=session_id,
                **ctx.metadata,
            )

    @asynccontextmanager
    async def aoperation(
        self,
        action: str,
        *,
        actor: str,
        inputs: Any = None,
        rationale: str | None = None,
        session_id: str | None = None,
        correlation_id: str | None = None,
    ) -> AsyncIterator[OperationLogContext]:
        """Async context manager emitting paired intent and outcome records with timing."""
        cid = self.log_intent(
            action,
            actor=actor,
            inputs=inputs,
            rationale=rationale,
            session_id=session_id,
            correlation_id=correlation_id,
        )
        ctx = OperationLogContext(correlation_id=cid, action=action, actor=actor)
        start = time.perf_counter()
        try:
            yield ctx
        except Exception as exc:
            ctx.status = "error"
            ctx.error_message = ctx.error_message or f"{type(exc).__name__}: {exc}"
            raise
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            self.log_outcome(
                action,
                actor=actor,
                status=ctx.status,
                correlation_id=cid,
                outputs=ctx.outputs,
                duration_ms=elapsed_ms,
                error_message=ctx.error_message,
                recovery_hint=ctx.recovery_hint,
                session_id=session_id,
                **ctx.metadata,
            )


def _resolve_level(level: str | int | None = None) -> int:
    if isinstance(level, int):
        return level
    raw = (level or os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    return getattr(logging, raw, logging.INFO)


def configure_logging(
    *,
    level: str | int | None = None,
    stream: TextIO | None = None,
    logger_name: str = "war_room",
) -> logging.Logger:
    """Configure the root ``war_room`` structured JSON logger without duplicating handlers."""
    resolved_level = _resolve_level(level)
    target_stream = stream if stream is not None else sys.stderr
    base = logging.getLogger(logger_name)
    base.setLevel(resolved_level)
    base.propagate = False

    existing = [h for h in base.handlers if getattr(h, _HANDLER_MARKER, False)]
    if existing and stream is None:
        for handler in existing:
            handler.setLevel(resolved_level)
        return base

    for handler in existing:
        base.removeHandler(handler)

    handler = logging.StreamHandler(target_stream)
    handler.setLevel(resolved_level)
    handler.setFormatter(StructuredJsonFormatter())
    setattr(handler, _HANDLER_MARKER, True)
    base.addHandler(handler)
    return base


def get_logger(
    name: str = "war_room",
    *,
    level: str | int | None = None,
    stream: TextIO | None = None,
) -> WarRoomLogger:
    """Return a :class:`WarRoomLogger` attached to the structured JSON hierarchy."""
    full_name = name if name.startswith("war_room") else f"war_room.{name}"
    if stream is not None:
        logger = configure_logging(level=level, stream=stream, logger_name=full_name)
        return WarRoomLogger(logger)

    root = logging.getLogger("war_room")
    if not any(getattr(h, _HANDLER_MARKER, False) for h in root.handlers):
        configure_logging(level=level, logger_name="war_room")
    logger = logging.getLogger(full_name)
    if level is not None:
        logger.setLevel(_resolve_level(level))
    return WarRoomLogger(logger)
