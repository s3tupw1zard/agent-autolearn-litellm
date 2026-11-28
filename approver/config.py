"""Approver configuration.

The approver deliberately has its own configuration namespace.  It never reads
the agent's ``litellm.yaml``, never imports the agent runtime, and never accepts
a credential value from a CLI argument.  Credentials are referenced by name and
resolved from the process environment at the moment a request is made.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from .errors import ConfigError

DEFAULT_ADMIN_REF = "env:APPROVER_LITELLM_ADMIN_KEY"
DEFAULT_SUBMITTER_REF = "env:APPROVER_LITELLM_SUBMITTER_KEY"

_REF_RE = re.compile(r"^env:([A-Za-z_][A-Za-z0-9_]*)$")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_AGENT_NAMESPACE = "AUTOLEARN_"


@dataclass(frozen=True)
class SecretRef:
    """A reference to an environment variable, never the value itself."""

    variable: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", self.variable):
            raise ConfigError("credential reference must name an environment variable")

    def __repr__(self) -> str:  # never render a value
        return "SecretRef(redacted)"

    def __str__(self) -> str:
        return f"env:{self.variable}"

    def resolve(self, environ: dict[str, str] | None = None) -> str | None:
        """Return the named environment value, or ``None`` when absent/empty."""

        value = (os.environ if environ is None else environ).get(self.variable)
        if value is None or not value.strip():
            return None
        return value


def _parse_ref(raw: str, label: str) -> SecretRef:
    match = _REF_RE.fullmatch(raw.strip())
    if match is None:
        raise ConfigError(f"{label} must use the form env:VARIABLE_NAME")
    return SecretRef(match.group(1))


def _parse_origin(raw: str) -> str:
    value = raw.strip()
    if not value:
        raise ConfigError("APPROVER_LITELLM_BASE_URL is required")
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"}:
        raise ConfigError("APPROVER_LITELLM_BASE_URL must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ConfigError("APPROVER_LITELLM_BASE_URL must not contain user information")
    if parts.path not in {"", "/"}:
        raise ConfigError("APPROVER_LITELLM_BASE_URL must be an origin without a path")
    if parts.query or parts.fragment:
        raise ConfigError("APPROVER_LITELLM_BASE_URL must not contain a query or fragment")
    host = parts.hostname
    if not host:
        raise ConfigError("APPROVER_LITELLM_BASE_URL must contain a host")
    try:
        port = parts.port
    except ValueError as exc:  # invalid port text
        raise ConfigError("APPROVER_LITELLM_BASE_URL contains an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ConfigError("APPROVER_LITELLM_BASE_URL contains an invalid port")
    if parts.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ConfigError("plain HTTP is only allowed for a loopback LiteLLM origin")
    netloc = host.lower()
    if ":" in netloc and not netloc.startswith("["):
        netloc = f"[{netloc}]"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"{parts.scheme}://{netloc}"


def _env_text(env: dict[str, str], name: str, default: str) -> str:
    value = env.get(name)
    if value is None:
        return default
    value = value.strip()
    if not value:
        raise ConfigError(f"{name} must not be empty")
    return value


def _env_int(
    env: dict[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip(), 10)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def _env_float(
    env: dict[str, str],
    name: str,
    default: float,
    *,
    minimum: float,
    maximum: float,
) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def _env_bool(env: dict[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean")


def _env_path(
    env: dict[str, str],
    name: str,
    default: Path,
    base_dir: Path,
) -> Path:
    raw = env.get(name)
    if raw is None or not raw.strip():
        path = default
    else:
        path = Path(raw.strip()).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings for the approver process."""

    base_url: str
    admin_key_ref: SecretRef
    submitter_key_ref: SecretRef
    allowlist_path: Path
    state_path: Path
    log_path: Path | None
    max_concurrency: int
    page_limit: int
    max_submissions: int
    request_timeout: float
    max_retries: int
    backoff_base: float
    dry_run: bool
    llm_enabled: bool
    expected_submitter: str | None
    state_max_entries: int


def load_settings(
    environ: dict[str, str] | None = None,
    base_dir: Path | str | None = None,
) -> Settings:
    """Read and validate the approver environment.

    This does not resolve credential values.  ``validate_credentials`` does that
    only for commands that actually contact LiteLLM.
    """

    env = dict(os.environ if environ is None else environ)
    base = Path(base_dir).expanduser() if base_dir is not None else Path.cwd()

    base_url = _parse_origin(env.get("APPROVER_LITELLM_BASE_URL", ""))
    admin_ref = _parse_ref(
        _env_text(env, "APPROVER_LITELLM_ADMIN_KEY_REF", DEFAULT_ADMIN_REF),
        "APPROVER_LITELLM_ADMIN_KEY_REF",
    )
    submitter_ref = _parse_ref(
        _env_text(env, "APPROVER_LITELLM_SUBMITTER_KEY_REF", DEFAULT_SUBMITTER_REF),
        "APPROVER_LITELLM_SUBMITTER_KEY_REF",
    )
    if admin_ref.variable.upper().startswith(_AGENT_NAMESPACE):
        raise ConfigError("the admin credential must not use the agent credential namespace")
    if admin_ref == submitter_ref:
        raise ConfigError("the admin and submitter credentials must be distinct references")

    default_allowlist = Path(__file__).with_name("allowlist.txt")
    allowlist_path = _env_path(env, "APPROVER_ALLOWLIST_FILE", default_allowlist, base)
    state_path = _env_path(env, "APPROVER_STATE_FILE", base / "approver-state.json", base)

    log_path: Path | None
    if env.get("APPROVER_LOG_FILE", "").strip():
        log_path = _env_path(env, "APPROVER_LOG_FILE", base / "approver.log", base)
    else:
        log_path = None

    expected_submitter_raw = env.get("APPROVER_EXPECTED_SUBMITTER", "").strip()
    expected_submitter: str | None = expected_submitter_raw or None
    if expected_submitter is not None and len(expected_submitter) > 200:
        raise ConfigError("APPROVER_EXPECTED_SUBMITTER is too long")

    return Settings(
        base_url=base_url,
        admin_key_ref=admin_ref,
        submitter_key_ref=submitter_ref,
        allowlist_path=allowlist_path,
        state_path=state_path,
        log_path=log_path,
        max_concurrency=_env_int(
            env, "APPROVER_MAX_CONCURRENCY", 4, minimum=1, maximum=16
        ),
        page_limit=_env_int(env, "APPROVER_PAGE_LIMIT", 20, minimum=1, maximum=100),
        max_submissions=_env_int(
            env, "APPROVER_MAX_SUBMISSIONS", 200, minimum=0, maximum=1000
        ),
        request_timeout=_env_float(
            env, "APPROVER_REQUEST_TIMEOUT", 10.0, minimum=0.5, maximum=120.0
        ),
        max_retries=_env_int(env, "APPROVER_MAX_RETRIES", 2, minimum=0, maximum=5),
        backoff_base=_env_float(
            env, "APPROVER_BACKOFF_BASE", 0.5, minimum=0.0, maximum=30.0
        ),
        dry_run=_env_bool(env, "APPROVER_DRY_RUN", False),
        llm_enabled=_env_bool(env, "APPROVER_LLM_ENABLED", False),
        expected_submitter=expected_submitter,
        state_max_entries=_env_int(
            env, "APPROVER_STATE_MAX_ENTRIES", 5000, minimum=100, maximum=100000
        ),
    )


def validate_credentials(settings: Settings, environ: dict[str, str] | None = None) -> None:
    """Ensure both credentials are present and distinct without retaining them."""

    env = os.environ if environ is None else environ
    admin = settings.admin_key_ref.resolve(env)
    submitter = settings.submitter_key_ref.resolve(env)
    if admin is None:
        raise ConfigError(f"{settings.admin_key_ref.variable} is not set")
    if submitter is None:
        raise ConfigError(f"{settings.submitter_key_ref.variable} is not set")
    if admin == submitter:
        raise ConfigError("the admin and submitter credentials must not be the same value")


def redacted_summary(settings: Settings) -> dict[str, object]:
    """A safe configuration summary; references are shown, values are not."""

    return {
        "base_url": settings.base_url,
        "admin_key_ref": str(settings.admin_key_ref),
        "submitter_key_ref": str(settings.submitter_key_ref),
        "allowlist_file": str(settings.allowlist_path),
        "state_file": str(settings.state_path),
        "log_file": str(settings.log_path) if settings.log_path else None,
        "max_concurrency": settings.max_concurrency,
        "page_limit": settings.page_limit,
        "max_submissions": settings.max_submissions,
        "request_timeout": settings.request_timeout,
        "max_retries": settings.max_retries,
        "backoff_base": settings.backoff_base,
        "dry_run": settings.dry_run,
        "llm_enabled": settings.llm_enabled,
        "expected_submitter": settings.expected_submitter,
    }


def with_overrides(
    settings: Settings,
    *,
    max_concurrency: int | None = None,
    max_submissions: int | None = None,
) -> Settings:
    """Apply validated CLI overrides to a settings object."""

    changes: dict[str, object] = {}
    if max_concurrency is not None:
        if not 1 <= max_concurrency <= 16:
            raise ConfigError("concurrency must be between 1 and 16")
        changes["max_concurrency"] = max_concurrency
    if max_submissions is not None:
        if not 0 <= max_submissions <= 1000:
            raise ConfigError("max submissions must be between 0 and 1000")
        changes["max_submissions"] = max_submissions
    return replace(settings, **changes) if changes else settings
