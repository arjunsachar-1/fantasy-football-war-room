"""Persistent SQLite store for sessions, messages, user preferences, and memory notes.

All text and structured payloads are scrubbed through
:mod:`agent.observability.pii_redactor` **before** being written to SQLite.
Also exposes :func:`create_adk_session_service` backed by ADK's
``SqliteSessionService`` (or ``InMemorySessionService`` for ephemeral tests).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.sessions import BaseSessionService, InMemorySessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService

from agent.observability.pii_redactor import redact_data, redact_text

DEFAULT_DB_PATH = ".war_room/war_room.db"
DEFAULT_ADK_DB_PATH = ".war_room/adk_sessions.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    agent_name TEXT,
    created_at TEXT NOT NULL,
    compacted INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session_compacted
    ON messages(session_id, compacted, id);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id TEXT NOT NULL,
    pref_key TEXT NOT NULL,
    pref_value_json TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    source_session_id TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, pref_key)
);

CREATE TABLE IF NOT EXISTS memory_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    session_id TEXT,
    category TEXT NOT NULL DEFAULT 'general',
    note TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_notes_user
    ON memory_notes(user_id, id DESC);
"""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


class SQLiteSessionStore:
    """Thread-safe, PII-redacting SQLite store for War Room session & preference memory."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw_path = str(db_path if db_path is not None else os.getenv("WAR_ROOM_DB_PATH", DEFAULT_DB_PATH))
        self.db_path = raw_path
        self._is_memory = raw_path == ":memory:"
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        if not self._is_memory:
            Path(raw_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            if not self._is_memory:
                conn.execute("PRAGMA journal_mode = WAL;")
            self._conn = conn
        return self._conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._get_conn()
            conn.executescript(_SCHEMA_SQL)
            conn.commit()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def ensure_session(
        self,
        session_id: str,
        *,
        user_id: str = "default_user",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a session row if missing (or update timestamp) and return it."""
        now = _utc_now()
        safe_user = redact_text(user_id)
        safe_meta = json.dumps(redact_data(metadata or {}), default=str)
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO sessions (session_id, user_id, created_at, updated_at, metadata_json, summary)
                    VALUES (?, ?, ?, ?, ?, NULL)
                    """,
                    (session_id, safe_user, now, now, safe_meta),
                )
            else:
                if metadata is not None:
                    existing_meta = json.loads(row["metadata_json"] or "{}")
                    existing_meta.update(redact_data(metadata))
                    conn.execute(
                        "UPDATE sessions SET updated_at = ?, metadata_json = ? WHERE session_id = ?",
                        (now, json.dumps(existing_meta, default=str), session_id),
                    )
                else:
                    conn.execute(
                        "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                        (now, session_id),
                    )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            assert updated is not None
            return self._row_to_session(updated)

    def _row_to_session(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "user_id": row["user_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
            "summary": row["summary"],
        }

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """Fetch session metadata and compacted summary, or ``None``."""
        with self._lock:
            row = self._get_conn().execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._row_to_session(row) if row is not None else None

    def append_message(
        self,
        session_id: str,
        *,
        role: str,
        content: str,
        user_id: str = "default_user",
        agent_name: str | None = None,
    ) -> int:
        """Append a PII-redacted message to ``session_id`` and return its row ID."""
        now = _utc_now()
        safe_content = redact_text(content)
        with self._lock:
            self.ensure_session(session_id, user_id=user_id)
            conn = self._get_conn()
            cur = conn.execute(
                """
                INSERT INTO messages (session_id, role, content, agent_name, created_at, compacted)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (session_id, role, safe_content, agent_name, now),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def get_messages(
        self,
        session_id: str,
        *,
        include_compacted: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return messages for ``session_id`` ordered chronologically."""
        with self._lock:
            conn = self._get_conn()
            sql = "SELECT * FROM messages WHERE session_id = ?"
            params: list[Any] = [session_id]
            if not include_compacted:
                sql += " AND compacted = 0"
            sql += " ORDER BY id ASC"
            rows = conn.execute(sql, params).fetchall()
            if limit is not None and limit > 0:
                rows = rows[-limit:]
            return [
                {
                    "id": r["id"],
                    "session_id": r["session_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "agent_name": r["agent_name"],
                    "created_at": r["created_at"],
                    "compacted": bool(r["compacted"]),
                }
                for r in rows
            ]

    def mark_messages_compacted(
        self,
        session_id: str,
        message_ids: list[int],
        *,
        summary: str,
    ) -> None:
        """Mark ``message_ids`` as compacted and persist the updated session summary."""
        now = _utc_now()
        safe_summary = redact_text(summary)
        with self._lock:
            conn = self._get_conn()
            if message_ids:
                placeholders = ",".join("?" for _ in message_ids)
                conn.execute(
                    f"UPDATE messages SET compacted = 1 WHERE session_id = ? AND id IN ({placeholders})",
                    [session_id, *message_ids],
                )
            conn.execute(
                "UPDATE sessions SET summary = ?, updated_at = ? WHERE session_id = ?",
                (safe_summary, now, session_id),
            )
            conn.commit()

    def update_summary(self, session_id: str, summary: str) -> None:
        """Overwrite the stored compacted summary for ``session_id``."""
        self.mark_messages_compacted(session_id, [], summary=summary)

    def get_summary(self, session_id: str) -> str | None:
        """Return the compacted summary for ``session_id``, if any."""
        session = self.get_session(session_id)
        return session["summary"] if session is not None else None

    def set_preference(
        self,
        user_id: str,
        key: str,
        value: Any,
        *,
        confidence: float = 1.0,
        source_session_id: str | None = None,
    ) -> None:
        """Upsert a PII-redacted user preference (e.g., ``strategy='win_now'``)."""
        now = _utc_now()
        safe_user = redact_text(user_id)
        safe_key = key.strip().lower()
        safe_val = json.dumps(redact_data(value), default=str)
        clamped_conf = max(0.0, min(1.0, float(confidence)))
        with self._lock:
            conn = self._get_conn()
            conn.execute(
                """
                INSERT INTO user_preferences (user_id, pref_key, pref_value_json, confidence, source_session_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, pref_key) DO UPDATE SET
                    pref_value_json = excluded.pref_value_json,
                    confidence = excluded.confidence,
                    source_session_id = excluded.source_session_id,
                    updated_at = excluded.updated_at
                """,
                (safe_user, safe_key, safe_val, clamped_conf, source_session_id, now),
            )
            conn.commit()

    def get_preferences(self, user_id: str) -> dict[str, Any]:
        """Return ``{pref_key: value}`` for ``user_id``."""
        safe_user = redact_text(user_id)
        with self._lock:
            rows = self._get_conn().execute(
                "SELECT pref_key, pref_value_json FROM user_preferences WHERE user_id = ? ORDER BY pref_key ASC",
                (safe_user,),
            ).fetchall()
            return {r["pref_key"]: json.loads(r["pref_value_json"]) for r in rows}

    def get_preference_records(self, user_id: str) -> list[dict[str, Any]]:
        """Return full preference rows including confidence and timestamps."""
        safe_user = redact_text(user_id)
        with self._lock:
            rows = self._get_conn().execute(
                "SELECT * FROM user_preferences WHERE user_id = ? ORDER BY pref_key ASC",
                (safe_user,),
            ).fetchall()
            return [
                {
                    "user_id": r["user_id"],
                    "key": r["pref_key"],
                    "value": json.loads(r["pref_value_json"]),
                    "confidence": r["confidence"],
                    "source_session_id": r["source_session_id"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def add_memory_note(
        self,
        user_id: str,
        note: str,
        *,
        category: str = "general",
        session_id: str | None = None,
    ) -> int:
        """Store a deduplicated, PII-redacted long-term memory note."""
        safe_user = redact_text(user_id)
        safe_note = redact_text(note).strip()
        if not safe_note:
            return 0
        now = _utc_now()
        with self._lock:
            conn = self._get_conn()
            existing = conn.execute(
                "SELECT id FROM memory_notes WHERE user_id = ? AND category = ? AND note = ?",
                (safe_user, category, safe_note),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO memory_notes (user_id, session_id, category, note, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (safe_user, session_id, category, safe_note, now),
            )
            conn.commit()
            return int(cur.lastrowid or 0)

    def get_memory_notes(
        self,
        user_id: str,
        *,
        category: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return the most recent memory notes for ``user_id`` (newest first)."""
        safe_user = redact_text(user_id)
        with self._lock:
            sql = "SELECT * FROM memory_notes WHERE user_id = ?"
            params: list[Any] = [safe_user]
            if category is not None:
                sql += " AND category = ?"
                params.append(category)
            sql += " ORDER BY id DESC LIMIT ?"
            params.append(max(1, limit))
            rows = self._get_conn().execute(sql, params).fetchall()
            return [
                {
                    "id": r["id"],
                    "user_id": r["user_id"],
                    "session_id": r["session_id"],
                    "category": r["category"],
                    "note": r["note"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def build_user_context_block(
        self,
        user_id: str,
        *,
        session_id: str | None = None,
        max_notes: int = 8,
    ) -> str:
        """Render saved preferences, recent notes, and compacted summary for prompt injection."""
        prefs = self.get_preferences(user_id)
        notes = self.get_memory_notes(user_id, limit=max_notes)
        summary = self.get_summary(session_id) if session_id else None

        sections: list[str] = []
        if prefs:
            pref_lines = [f"- {k}: {json.dumps(v, ensure_ascii=False)}" for k, v in prefs.items()]
            sections.append("Saved Manager Preferences:\n" + "\n".join(pref_lines))
        if notes:
            note_lines = [f"- [{n['category']}] {n['note']}" for n in reversed(notes)]
            sections.append("Recent War Room Memory Notes:\n" + "\n".join(note_lines))
        if summary:
            sections.append(f"Compacted Earlier Conversation Summary:\n{summary}")

        if not sections:
            return "No saved manager preferences or prior compacted context yet."
        return "\n\n".join(sections)


def create_adk_session_service(
    db_path: str | Path | None = None,
    *,
    in_memory: bool = False,
) -> BaseSessionService:
    """Create an ADK ``BaseSessionService`` (persistent SQLite by default)."""
    if in_memory:
        return InMemorySessionService()
    raw = str(db_path if db_path is not None else os.getenv("ADK_SESSION_DB_PATH", DEFAULT_ADK_DB_PATH))
    if raw == ":memory:":
        return InMemorySessionService()
    resolved = Path(raw).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return SqliteSessionService(str(resolved))


_store_lock = threading.RLock()
_default_store: SQLiteSessionStore | None = None


def get_session_store(db_path: str | Path | None = None) -> SQLiteSessionStore:
    """Return the shared default :class:`SQLiteSessionStore` (or create one for ``db_path``)."""
    global _default_store
    if db_path is not None:
        return SQLiteSessionStore(db_path=db_path)
    with _store_lock:
        if _default_store is None:
            _default_store = SQLiteSessionStore()
        return _default_store


def set_session_store(store: SQLiteSessionStore) -> None:
    """Override the shared default :class:`SQLiteSessionStore` (useful in tests)."""
    global _default_store
    with _store_lock:
        _default_store = store


def reset_session_store() -> None:
    """Close and clear the shared default :class:`SQLiteSessionStore`."""
    global _default_store
    with _store_lock:
        if _default_store is not None:
            _default_store.close()
            _default_store = None
