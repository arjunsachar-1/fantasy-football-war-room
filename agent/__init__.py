"""Fantasy Football Waiver Wire & Trade War Room ADK package.

Uses lazy attribute loading (PEP 562) for ``agent``, ``app``, and ``root_agent``
so importing lightweight submodules (e.g., ``agent.observability``) or
``infra.secrets`` never triggers circular imports or eager environment setup,
while remaining fully compatible with ``adk web`` and ``adk run``.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = ["agent", "app", "root_agent"]


def __getattr__(name: str) -> Any:
    if name == "agent":
        return importlib.import_module("agent.agent")
    if name in {"app", "root_agent"}:
        mod = importlib.import_module("agent.agent")
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
