"""PII and secret redaction utilities applied before logging, tracing, or storage.

Scrubs:
- Email addresses
- Phone numbers (US and common international formats)
- API keys, bearer tokens, JWTs, cookies, and key-value credentials
- League IDs (explicit fields, URL segments, prefixed synthetic IDs, long numeric
  Sleeper-style IDs, and runtime-registered IDs)
"""

from __future__ import annotations

import dataclasses
import os
import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import BaseModel

REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"
REDACTED_TOKEN = "[REDACTED_TOKEN]"
REDACTED_LEAGUE_ID = "[REDACTED_LEAGUE_ID]"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b")
# Matches both legacy Google API keys (AIza...) and newer AI Studio auth keys (AQ....).
_GOOGLE_KEY_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{20,}|AQ\.[0-9A-Za-z_-]{30,})\b")
_VENDOR_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|ya29\.[A-Za-z0-9._-]{16,}"
    r"|tok_[A-Za-z0-9_-]{12,}"
    r")\b"
)

_KV_SECRET_RE = re.compile(
    r"(?i)\b("
    r"api[_-]?key|google[_-]?api[_-]?key|gemini[_-]?api[_-]?key"
    r"|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token"
    r"|approval[_-]?token|session[_-]?token|token"
    r"|client[_-]?secret|secret|password|passwd|private[_-]?key"
    r"|authorization|cookie|espn_s2|swid"
    r")\b(\s*[:=]\s*)(['\"]?)([^'\"\s,;}\]]+)(\3)"
)

_KV_LEAGUE_ID_RE = re.compile(
    r"(?i)\b(league[_-]?id|sleeper[_-]?league[_-]?id)\b"
    r"(\s*[:=]\s*)(['\"]?)([^'\"\s,;}\]]+)(\3)"
)
_URL_LEAGUE_ID_RE = re.compile(r"(?i)(/leagues?/)([A-Za-z0-9_-]{4,})")
_PREFIXED_LEAGUE_ID_RE = re.compile(r"\blg_[A-Za-z0-9_-]{3,}\b")
_SLEEPER_NUMERIC_ID_RE = re.compile(r"(?<!\d)\d{15,20}(?!\d)")

# Phone patterns intentionally require separators or parentheses so dates,
# 4-digit trade values, and player IDs (e.g., p_0101) are never altered.
_US_PHONE_RE = re.compile(
    r"(?<![\w-])(?:\+?1[-.\s]?)?(?:\(\d{3}\)[-.\s]?|\b\d{3}[-.\s])\d{3}[-.\s]\d{4}\b(?![\w-])"
)
_INTL_PHONE_RE = re.compile(
    r"(?<!\w)\+[1-9]\d{0,2}[-.\s]\(?\d{1,4}\)?[-.\s]\d{2,4}[-.\s]\d{3,4}(?!\w)"
)

_EMAIL_KEYS = frozenset({"email", "email_address", "user_email", "manager_email", "contact_email"})
_PHONE_KEYS = frozenset({"phone", "phone_number", "mobile", "mobile_number", "cell", "telephone"})
_LEAGUE_ID_KEYS = frozenset({"league_id", "sleeper_league_id", "external_league_id"})
_TOKEN_KEYS = frozenset(
    {
        "api_key",
        "google_api_key",
        "gemini_api_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth_token",
        "approval_token",
        "approval_token_hash",
        "session_token",
        "secret",
        "client_secret",
        "password",
        "passwd",
        "private_key",
        "authorization",
        "cookie",
        "cookies",
        "espn_s2",
        "swid",
        "credentials",
    }
)


def _normalize_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


class PIIRedactor:
    """Thread-safe redactor for unstructured text and nested Python payloads."""

    def __init__(self, extra_league_ids: Iterable[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._league_ids: set[str] = set()
        if extra_league_ids:
            for lid in extra_league_ids:
                self.register_league_id(lid)

    def register_league_id(self, league_id: str | None) -> None:
        """Register an additional league ID to scrub from text and payloads."""
        if not league_id:
            return
        cleaned = str(league_id).strip()
        if len(cleaned) >= 3 and cleaned != REDACTED_LEAGUE_ID:
            with self._lock:
                self._league_ids.add(cleaned)

    def clear_registered_league_ids(self) -> None:
        """Clear dynamically registered league IDs (useful in tests)."""
        with self._lock:
            self._league_ids.clear()

    def _active_league_ids(self, extra_league_ids: Iterable[str] | None = None) -> list[str]:
        with self._lock:
            ids = set(self._league_ids)
        env_lid = os.getenv("SLEEPER_LEAGUE_ID", "").strip()
        if len(env_lid) >= 3:
            ids.add(env_lid)
        if extra_league_ids:
            for lid in extra_league_ids:
                cleaned = str(lid).strip()
                if len(cleaned) >= 3 and cleaned != REDACTED_LEAGUE_ID:
                    ids.add(cleaned)
        # Longest first so substrings cannot partially mask longer IDs.
        return sorted(ids, key=len, reverse=True)

    def redact_text(
        self,
        text: str,
        *,
        extra_league_ids: Iterable[str] | None = None,
    ) -> str:
        """Return a copy of ``text`` with PII, tokens, and league IDs scrubbed."""
        if not text:
            return text

        out = text
        # 1. Tokens & credentials first (so embedded chars aren't treated as emails/phones).
        out = _BEARER_RE.sub(rf"\1{REDACTED_TOKEN}", out)
        out = _JWT_RE.sub(REDACTED_TOKEN, out)
        out = _GOOGLE_KEY_RE.sub(REDACTED_TOKEN, out)
        out = _VENDOR_TOKEN_RE.sub(REDACTED_TOKEN, out)
        out = _KV_SECRET_RE.sub(rf"\1\2\3{REDACTED_TOKEN}\5", out)

        # 2. League IDs (before phone regexes so long digit strings are tagged accurately).
        out = _KV_LEAGUE_ID_RE.sub(rf"\1\2\3{REDACTED_LEAGUE_ID}\5", out)
        out = _URL_LEAGUE_ID_RE.sub(rf"\1{REDACTED_LEAGUE_ID}", out)
        out = _PREFIXED_LEAGUE_ID_RE.sub(REDACTED_LEAGUE_ID, out)
        out = _SLEEPER_NUMERIC_ID_RE.sub(REDACTED_LEAGUE_ID, out)
        for lid in self._active_league_ids(extra_league_ids):
            out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(lid)}(?![A-Za-z0-9])", REDACTED_LEAGUE_ID, out)

        # 3. Emails and phone numbers.
        out = _EMAIL_RE.sub(REDACTED_EMAIL, out)
        out = _INTL_PHONE_RE.sub(REDACTED_PHONE, out)
        out = _US_PHONE_RE.sub(REDACTED_PHONE, out)
        return out

    def redact_data(
        self,
        value: Any,
        *,
        extra_league_ids: Iterable[str] | None = None,
        _seen: set[int] | None = None,
    ) -> Any:
        """Recursively redact a mapping, sequence, Pydantic model, dataclass, or string."""
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return self.redact_text(value, extra_league_ids=extra_league_ids)
        if isinstance(value, bytes):
            return self.redact_text(
                value.decode("utf-8", errors="replace"),
                extra_league_ids=extra_league_ids,
            )

        seen = set() if _seen is None else _seen
        obj_id = id(value)
        if obj_id in seen:
            return "[CIRCULAR_REF]"

        if isinstance(value, BaseModel):
            seen.add(obj_id)
            return self.redact_data(
                value.model_dump(mode="json"),
                extra_league_ids=extra_league_ids,
                _seen=seen,
            )
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            seen.add(obj_id)
            return self.redact_data(
                dataclasses.asdict(value),
                extra_league_ids=extra_league_ids,
                _seen=seen,
            )
        if isinstance(value, Mapping):
            seen.add(obj_id)
            redacted: dict[Any, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                norm = _normalize_key(key_str)
                if v not in (None, ""):
                    if norm in _TOKEN_KEYS:
                        redacted[k] = REDACTED_TOKEN
                        continue
                    if norm in _EMAIL_KEYS:
                        redacted[k] = REDACTED_EMAIL
                        continue
                    if norm in _PHONE_KEYS:
                        redacted[k] = REDACTED_PHONE
                        continue
                    if norm in _LEAGUE_ID_KEYS:
                        redacted[k] = REDACTED_LEAGUE_ID
                        continue
                redacted[k] = self.redact_data(v, extra_league_ids=extra_league_ids, _seen=seen)
            return redacted
        if isinstance(value, list):
            seen.add(obj_id)
            return [
                self.redact_data(item, extra_league_ids=extra_league_ids, _seen=seen)
                for item in value
            ]
        if isinstance(value, tuple):
            seen.add(obj_id)
            return tuple(
                self.redact_data(item, extra_league_ids=extra_league_ids, _seen=seen)
                for item in value
            )
        if isinstance(value, (set, frozenset)):
            seen.add(obj_id)
            return [
                self.redact_data(item, extra_league_ids=extra_league_ids, _seen=seen)
                for item in sorted(value, key=str)
            ]

        return self.redact_text(str(value), extra_league_ids=extra_league_ids)

    def contains_pii(
        self,
        text: str,
        *,
        extra_league_ids: Iterable[str] | None = None,
    ) -> bool:
        """Return True if ``redact_text`` would alter ``text``."""
        if not text:
            return False
        return self.redact_text(text, extra_league_ids=extra_league_ids) != text


_DEFAULT_REDACTOR = PIIRedactor()


def get_redactor() -> PIIRedactor:
    """Return the shared default :class:`PIIRedactor` instance."""
    return _DEFAULT_REDACTOR


def register_league_id(league_id: str | None) -> None:
    """Register a league ID on the default redactor."""
    _DEFAULT_REDACTOR.register_league_id(league_id)


def clear_registered_league_ids() -> None:
    """Clear dynamically registered league IDs on the default redactor."""
    _DEFAULT_REDACTOR.clear_registered_league_ids()


def redact_text(text: str, *, extra_league_ids: Iterable[str] | None = None) -> str:
    """Scrub PII, secrets, and league IDs from ``text``."""
    return _DEFAULT_REDACTOR.redact_text(text, extra_league_ids=extra_league_ids)


def redact_data(value: Any, *, extra_league_ids: Iterable[str] | None = None) -> Any:
    """Recursively scrub PII, secrets, and league IDs from ``value``."""
    return _DEFAULT_REDACTOR.redact_data(value, extra_league_ids=extra_league_ids)


def contains_pii(text: str, *, extra_league_ids: Iterable[str] | None = None) -> bool:
    """Return True if ``text`` contains any detectable PII, token, or league ID."""
    return _DEFAULT_REDACTOR.contains_pii(text, extra_league_ids=extra_league_ids)
