"""Google Cloud Secret Manager client with safe local ``.env`` fallback.

Resolution policy for :func:`get_secret`:
- ``USE_SECRET_MANAGER=true``: query Secret Manager first (when a project ID is
  available); on any error, log a redacted warning and fall back to env / ``.env``.
- ``USE_SECRET_MANAGER=false``: skip Secret Manager and read env / ``.env`` directly.
- ``USE_SECRET_MANAGER`` unset: query Secret Manager if ``GOOGLE_CLOUD_PROJECT`` (or
  explicit ``project_id``) is set, falling back to env / ``.env`` on error.

Secret values are never logged or exposed in ``repr()``.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from agent.observability.logger import get_logger
from agent.observability.pii_redactor import register_league_id

_logger = get_logger("secrets")
_REPO_ROOT = Path(__file__).resolve().parent.parent
_cache_lock = threading.RLock()
_secret_cache: dict[tuple[str, str, str], str] = {}
_dotenv_loaded = False

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _parse_optional_bool(raw: str | None) -> bool | None:
    if raw is None or not raw.strip():
        return None
    lowered = raw.strip().lower()
    if lowered in _TRUTHY:
        return True
    if lowered in _FALSY:
        return False
    return None


def _ensure_dotenv_loaded(dotenv_path: Path | None = None) -> None:
    global _dotenv_loaded
    if dotenv_path is not None:
        load_dotenv(dotenv_path=dotenv_path, override=False)
        return
    if not _dotenv_loaded:
        candidate = _REPO_ROOT / ".env"
        if candidate.is_file():
            load_dotenv(dotenv_path=candidate, override=False)
        else:
            load_dotenv(override=False)
        _dotenv_loaded = True


def _fetch_from_secret_manager(
    secret_name: str,
    *,
    project_id: str,
    version: str = "latest",
    timeout_seconds: float = 5.0,
    client: Any = None,
) -> str | None:
    cache_key = (project_id, secret_name, version)
    with _cache_lock:
        if cache_key in _secret_cache:
            return _secret_cache[cache_key]

    try:
        if client is None:
            from google.cloud import secretmanager

            client = secretmanager.SecretManagerServiceClient()
        resource_name = f"projects/{project_id}/secrets/{secret_name}/versions/{version}"
        response = client.access_secret_version(
            request={"name": resource_name},
            timeout=timeout_seconds,
        )
        value = response.payload.data.decode("utf-8").strip()
    except Exception as exc:
        _logger.warning(
            "Secret Manager lookup failed; falling back to local environment.",
            secret_name=secret_name,
            version=version,
            error_type=type(exc).__name__,
        )
        return None

    if value:
        with _cache_lock:
            _secret_cache[cache_key] = value
        return value
    return None


def clear_secret_cache() -> None:
    """Clear the in-process Secret Manager cache."""
    with _cache_lock:
        _secret_cache.clear()


def get_secret_with_source(
    secret_name: str,
    *,
    env_var: str | None = None,
    project_id: str | None = None,
    version: str | None = None,
    default: str | None = None,
    use_secret_manager: bool | None = None,
    dotenv_path: Path | None = None,
    timeout_seconds: float = 5.0,
    client: Any = None,
) -> tuple[str | None, str]:
    """Fetch a secret and return ``(value, source)`` where source is
    ``'secret_manager'``, ``'env'``, ``'default'``, or ``'unset'``.
    """
    _ensure_dotenv_loaded(dotenv_path)
    target_env = env_var or secret_name
    resolved_project = (project_id or os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip() or None
    resolved_version = (version or os.getenv("SECRET_MANAGER_VERSION", "latest")).strip() or "latest"

    if use_secret_manager is None:
        flag = _parse_optional_bool(os.getenv("USE_SECRET_MANAGER"))
        should_try_sm = flag if flag is not None else (resolved_project is not None)
    else:
        should_try_sm = use_secret_manager

    if should_try_sm and resolved_project:
        sm_value = _fetch_from_secret_manager(
            secret_name,
            project_id=resolved_project,
            version=resolved_version,
            timeout_seconds=timeout_seconds,
            client=client,
        )
        if sm_value:
            return sm_value, "secret_manager"
    elif should_try_sm and not resolved_project:
        _logger.warning(
            "USE_SECRET_MANAGER is enabled but GOOGLE_CLOUD_PROJECT is unset; "
            "falling back to local environment.",
            secret_name=secret_name,
        )

    env_val = os.getenv(target_env)
    if env_val is not None and env_val.strip():
        return env_val.strip(), "env"

    if default is not None:
        return default, "default"
    return None, "unset"


def get_secret(
    secret_name: str,
    *,
    env_var: str | None = None,
    project_id: str | None = None,
    version: str | None = None,
    default: str | None = None,
    use_secret_manager: bool | None = None,
    dotenv_path: Path | None = None,
    timeout_seconds: float = 5.0,
    client: Any = None,
) -> str | None:
    """Resolve ``secret_name`` from Google Cloud Secret Manager with local ``.env`` fallback."""
    value, _ = get_secret_with_source(
        secret_name,
        env_var=env_var,
        project_id=project_id,
        version=version,
        default=default,
        use_secret_manager=use_secret_manager,
        dotenv_path=dotenv_path,
        timeout_seconds=timeout_seconds,
        client=client,
    )
    return value


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved runtime configuration with sensitive fields hidden from ``repr``."""

    google_api_key: str | None = field(default=None, repr=False)
    google_cloud_project: str | None = None
    data_mode: str = "mock"
    use_vertexai: bool = False
    sleeper_league_id: str | None = field(default=None, repr=False)
    api_key_source: str = "unset"

    @property
    def has_api_key(self) -> bool:
        return bool(self.google_api_key)


def load_runtime_config(
    *,
    dotenv_path: Path | None = None,
    use_secret_manager: bool | None = None,
    client: Any = None,
) -> RuntimeConfig:
    """Load ``GOOGLE_CLOUD_PROJECT``, ``GOOGLE_API_KEY``, and runtime flags."""
    _ensure_dotenv_loaded(dotenv_path)

    project_id = (os.getenv("GOOGLE_CLOUD_PROJECT", "")).strip() or None
    api_key_secret_name = (
        os.getenv("SECRET_MANAGER_API_KEY_NAME", "GOOGLE_API_KEY").strip() or "GOOGLE_API_KEY"
    )
    api_key, source = get_secret_with_source(
        api_key_secret_name,
        env_var="GOOGLE_API_KEY",
        project_id=project_id,
        use_secret_manager=use_secret_manager,
        dotenv_path=dotenv_path,
        client=client,
    )
    data_mode = (os.getenv("DATA_MODE", "mock") or "mock").strip().lower()
    use_vertexai = bool(_parse_optional_bool(os.getenv("GOOGLE_GENAI_USE_VERTEXAI")))
    sleeper_league_id = (os.getenv("SLEEPER_LEAGUE_ID", "")).strip() or None

    return RuntimeConfig(
        google_api_key=api_key,
        google_cloud_project=project_id,
        data_mode=data_mode,
        use_vertexai=use_vertexai,
        sleeper_league_id=sleeper_league_id,
        api_key_source=source,
    )


def bootstrap_environment(
    *,
    dotenv_path: Path | None = None,
    use_secret_manager: bool | None = None,
) -> RuntimeConfig:
    """Load secrets/config and populate ``os.environ`` for ADK without failing offline.

    Does not raise when ``GOOGLE_API_KEY`` is unset so mock-mode tools, schemas,
    guardrails, and offline smoke tests run cleanly without credentials.
    """
    config = load_runtime_config(
        dotenv_path=dotenv_path,
        use_secret_manager=use_secret_manager,
    )
    if config.google_api_key and (
        config.api_key_source == "secret_manager" or not os.getenv("GOOGLE_API_KEY")
    ):
        os.environ["GOOGLE_API_KEY"] = config.google_api_key
    if config.google_cloud_project and not os.getenv("GOOGLE_CLOUD_PROJECT"):
        os.environ["GOOGLE_CLOUD_PROJECT"] = config.google_cloud_project
    os.environ.setdefault("DATA_MODE", config.data_mode)
    if config.sleeper_league_id:
        register_league_id(config.sleeper_league_id)

    _logger.debug(
        "Runtime environment bootstrapped.",
        data_mode=config.data_mode,
        has_api_key=config.has_api_key,
        api_key_source=config.api_key_source,
        has_project=bool(config.google_cloud_project),
        use_vertexai=config.use_vertexai,
    )
    return config
