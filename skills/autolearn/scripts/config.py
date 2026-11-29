"""Typed configuration shared by the Python storage and future LiteLLM clients."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

try:
    import yaml
except ImportError:  # local defaults also work for callers without PyYAML
    yaml = None


Backend = Literal["local", "litellm"]


class ConfigError(ValueError):
    """A configuration error whose message contains only known field names."""


@dataclass(frozen=True, repr=False)
class ResolvedSecret:
    _value: str

    def __repr__(self) -> str:
        return "ResolvedSecret(<redacted>)"

    def reveal(self) -> str:
        """Return the credential at the point of use."""
        return self._value


@dataclass(frozen=True, repr=False)
class SecretRef:
    _env_name: str

    def __repr__(self) -> str:
        return "SecretRef(<redacted>)"

    def resolve(self, environ: Mapping[str, str] | None = None) -> ResolvedSecret | None:
        variables = os.environ if environ is None else environ
        value = variables.get(self._env_name)
        if value and value.isascii() and all(33 <= ord(char) <= 126 for char in value):
            return ResolvedSecret(value)
        return None


@dataclass(frozen=True)
class MemoryConfig:
    backend: Backend = "local"
    scope: Literal["user", "team"] = "user"
    conflict_strategy: Literal["immutable_events"] = "immutable_events"


@dataclass(frozen=True)
class SkillsConfig:
    backend: Backend = "local"


@dataclass(frozen=True)
class LiteLLMConfig:
    base_url: str | None = None
    storage_key_ref: SecretRef | None = field(default=None, repr=False)
    model_key_ref: SecretRef | None = field(default=None, repr=False)
    connect_timeout_seconds: float = 5
    read_timeout_seconds: float = 30
    deadline_seconds: float = 60
    max_retries: int = 2
    backoff_initial_seconds: float = 0.5
    backoff_max_seconds: float = 5
    offline: Literal["fail", "read_cache"] = "fail"
    cache_ttl_seconds: int = 0


@dataclass(frozen=True)
class DecisionsConfig:
    enabled: bool = False
    model: str | None = None
    base_url: str | None = None
    key_ref: SecretRef | None = field(default=None, repr=False)
    timeout_seconds: float = 10
    max_questions: int = 4
    context_budget_tokens: int = 4000
    question_budget_tokens: int = 1000
    max_calls_per_run: int = 1
    max_calls_per_day: int = 20


@dataclass(frozen=True)
class IdentityConfig:
    personas: Mapping[str, str]
    projects: Mapping[str, str]


@dataclass(frozen=True)
class BudgetConfig:
    context_budget_chars: int = 3000
    context_budget_tokens: int = 1500
    review_threshold: int = 5
    max_conversation_buffer: int = 50
    min_interval_ms: int = 180_000
    max_reviews_per_day: int = 60
    max_reviews_per_day_per_project: int = 0
    max_concurrent_reviews: int = 0
    max_review_tokens: int = 6000
    max_record_tokens: int = 1500
    review_timeout_ms: int = 1_800_000
    max_skill_changes_per_review: int = 1


@dataclass(frozen=True)
class AutolearnConfig:
    memory: MemoryConfig
    skills: SkillsConfig
    litellm: LiteLLMConfig
    identity: IdentityConfig
    budgets: BudgetConfig
    decisions: DecisionsConfig = field(default_factory=DecisionsConfig)


class _EnvOverride(str):
    """Mark environment strings so numeric parsing never coerces YAML strings."""


def _read_yaml(path: Path, *, legacy: bool = False) -> dict:
    # Report a fixed label only. YAML errors can quote the full input line.
    label = "config.yaml" if legacy else "litellm.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError):
        text = None
    if text is None:
        if legacy:
            return {}
        raise ConfigError(f"{label}: could not read configuration")
    if yaml is None:
        if legacy:
            return {}
        raise ConfigError(f"{label}: PyYAML is required to read configuration")

    class DuplicateKeyError(ValueError):
        pass

    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            mapping = super().construct_mapping(node, deep=deep)
            if len(mapping) != len(node.value):
                raise DuplicateKeyError
            return mapping

    error = None
    try:
        data = yaml.safe_load(text) if legacy else yaml.load(text, Loader=UniqueKeyLoader)
    except DuplicateKeyError:
        error = "duplicate keys are not allowed"
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
        error = "invalid YAML"
    if error:
        if legacy:
            return {}
        raise ConfigError(f"{label}: {error}")
    if data is None or (legacy and not isinstance(data, dict)):
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{label}: expected a mapping")
    return data


def _check_keys(values: dict, allowed, label: str) -> None:
    if values.keys() - set(allowed):
        raise ConfigError(f"{label}: unknown key")


def _section(raw: dict, name: str, defaults, env: Mapping[str, str], legacy=None) -> dict:
    values = raw.get(name, {})
    if not isinstance(values, dict):
        raise ConfigError(f"{name}: expected a mapping")
    _check_keys(values, defaults.__dataclass_fields__, name)
    result = {}
    for key in defaults.__dataclass_fields__:
        env_key = f"AUTOLEARN_{name.upper()}_{key.upper()}"
        if env_key in env:
            result[key] = _EnvOverride(env[env_key])
        elif key in values:
            result[key] = values[key]
        elif legacy is not None and key in legacy:
            result[key] = legacy[key]
        else:
            result[key] = getattr(defaults, key)
    return result


def _choice(value, field_name: str, choices: tuple[str, ...]):
    if not isinstance(value, str) or value not in choices:
        raise ConfigError(f"{field_name}: expected {' or '.join(choices)}")
    return str(value)


def _number(value, field_name: str, lower: int | float, upper: int | float, *, kind=int):
    cast_failed = False
    if isinstance(value, _EnvOverride):
        try:
            value = kind(value)
        except (ValueError, OverflowError):
            cast_failed = True
    types = (int,) if kind is int else (int, float)
    if cast_failed or type(value) not in types or not lower <= value <= upper:
        number_type = "an integer" if kind is int else "a number"
        raise ConfigError(f"{field_name}: expected {number_type} between {lower} and {upper}")
    return kind(value)


def validate_litellm_origin(value, *, field: str = "litellm.base_url") -> str | None:
    """Return a canonical proxy origin, or None for an unset origin."""
    if value is None:
        return None
    error = f"{field}: expected an HTTPS origin (HTTP only for loopback)"
    if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]+", value):
        raise ConfigError(error)
    if any(char in value for char in "\\?#%"):
        raise ConfigError(error)
    try:
        url = urlsplit(value)
        hostname = url.hostname or ""
        port = url.port
    except ValueError:
        url = None
    if url is None or not hostname or url.path not in ("", "/") or port == 0:
        raise ConfigError(error)
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        authority += f":{port}"
    # Require an exact authority to exclude userinfo and parser ambiguities.
    if url.netloc.lower() != authority:
        raise ConfigError(error)
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        address = None
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if address is None and not re.fullmatch(rf"{label}(?:\.{label})*", hostname):
        raise ConfigError(error)
    loopback = hostname == "localhost" or (address is not None and address.is_loopback)
    if url.scheme != "https" and not (url.scheme == "http" and loopback):
        raise ConfigError(error)
    return f"{url.scheme}://{authority}"


def _secret_ref(value, role: str, *, field: str | None = None) -> SecretRef | None:
    if value is None:
        return None
    label = field or f"litellm.{role}_key_ref"
    prefix = f"AUTOLEARN_LITELLM_{role.upper()}_KEY"
    if isinstance(value, str) and re.fullmatch(rf"env:{prefix}(?:_[A-Z0-9_]+)?", value):
        name = value.removeprefix("env:")
        if not {"ADMIN", "MASTER", "REF"}.intersection(name.split("_")):
            return SecretRef(name)
    raise ConfigError(f"{label}: expected a role-specific environment reference")


def _inference_ref(value) -> SecretRef | None:
    """Accept only the model/inference role, never the storage role."""
    if value is None:
        return None
    accepted = (
        r"AUTOLEARN_LITELLM_MODEL_KEY(?:_[A-Z0-9_]+)?",
        r"AUTOLEARN_INFERENCE_KEY(?:_[A-Z0-9_]+)?",
    )
    if isinstance(value, str) and any(
        re.fullmatch(rf"env:{pattern}", value) for pattern in accepted
    ):
        name = value.removeprefix("env:")
        if not {"ADMIN", "MASTER", "REF", "STORAGE"}.intersection(name.split("_")):
            return SecretRef(name)
    raise ConfigError("decisions.key_ref: expected an inference-role environment reference")


def _flag(value, field_name: str) -> bool:
    if isinstance(value, _EnvOverride):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    elif type(value) is bool:
        return value
    raise ConfigError(f"{field_name}: expected a boolean")


def _model_alias(value, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, _EnvOverride):
        value = str(value)
    if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]{1,200}", value):
        raise ConfigError(f"{field_name}: expected a model alias")
    return value


def _identity_map(value, field_name: str) -> Mapping[str, str]:
    def valid_label(label):
        return isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", label)

    if not isinstance(value, dict) or not all(
        valid_label(key) and valid_label(label) for key, label in value.items()
    ):
        raise ConfigError(f"{field_name}: expected a mapping of portable identifiers")
    return MappingProxyType(dict(value))


def _budgets(
    raw: dict, legacy: dict, env: Mapping[str, str], memory_backend: Backend,
) -> BudgetConfig:
    bounds = {
        "context_budget_chars": (1, 100_000),
        "context_budget_tokens": (1, 16_000),
        "review_threshold": (0, 10_000),
        "max_conversation_buffer": (0, 10_000),
        "min_interval_ms": (0, 86_400_000),
        "max_reviews_per_day": (0, 10_000),
        "max_reviews_per_day_per_project": (0, 10_000),
        "max_concurrent_reviews": (0, 32),
        "max_review_tokens": (1, 16_000),
        "max_record_tokens": (1, 16_000),
        "review_timeout_ms": (60_000, 86_400_000),
        "max_skill_changes_per_review": (0, 1),
    }
    # Central-mode defaults are deliberately lower than the local ones: one
    # review at a time, fewer reviews per day, and a longer message threshold.
    defaults = BudgetConfig()
    if memory_backend == "litellm":
        defaults = replace(
            defaults,
            review_threshold=10,
            max_reviews_per_day=20,
            max_reviews_per_day_per_project=10,
            max_concurrent_reviews=1,
        )
    # Inherit compatible values without interpreting or rejecting a legacy
    # runtime setting that an existing consumer handles differently.
    inherited = {}
    for name, (lower, upper) in bounds.items():
        value = legacy.get(name)
        if type(value) is int and lower <= value <= upper:
            inherited[name] = value
    values = _section(raw, "budgets", defaults, env, legacy=inherited)
    return BudgetConfig(**{
        name: _number(values[name], f"budgets.{name}", lower, upper)
        for name, (lower, upper) in bounds.items()
    })


def _decisions(raw: dict, env: Mapping[str, str]) -> DecisionsConfig:
    values = _section(raw, "decisions", DecisionsConfig(), env)
    context_budget = _number(
        values["context_budget_tokens"], "decisions.context_budget_tokens", 1, 65_536,
    )
    question_budget = _number(
        values["question_budget_tokens"], "decisions.question_budget_tokens", 1, 32_768,
    )
    if question_budget > context_budget:
        raise ConfigError(
            "decisions.question_budget_tokens: must not exceed decisions.context_budget_tokens"
        )
    return DecisionsConfig(
        enabled=_flag(values["enabled"], "decisions.enabled"),
        model=_model_alias(values["model"], "decisions.model"),
        base_url=validate_litellm_origin(values["base_url"], field="decisions.base_url"),
        key_ref=_inference_ref(values["key_ref"]),
        timeout_seconds=_number(
            values["timeout_seconds"], "decisions.timeout_seconds", 0.1, 120, kind=float,
        ),
        max_questions=_number(values["max_questions"], "decisions.max_questions", 1, 128),
        context_budget_tokens=context_budget,
        question_budget_tokens=question_budget,
        max_calls_per_run=_number(
            values["max_calls_per_run"], "decisions.max_calls_per_run", 0, 100,
        ),
        max_calls_per_day=_number(
            values["max_calls_per_day"], "decisions.max_calls_per_day", 0, 10_000,
        ),
    )


def load_config(
    home: Path | None = None,
    *,
    legacy_config: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> AutolearnConfig:
    """Read A02 config without writing files or resolving credentials."""
    env = os.environ if environ is None else environ
    if home is None:
        home = Path(env.get("AUTOLEARN_HOME", Path.home() / ".autolearn"))
    raw = _read_yaml(home / "litellm.yaml")
    _check_keys(
        raw, ("memory", "skills", "litellm", "identity", "budgets", "decisions"), "litellm.yaml",
    )

    memory = _section(raw, "memory", MemoryConfig(), env)
    memory_backend = _choice(memory["backend"], "memory.backend", ("local", "litellm"))
    skills = _section(raw, "skills", SkillsConfig(), env)
    proxy_defaults = LiteLLMConfig(cache_ttl_seconds=300 if memory_backend == "litellm" else 0)
    proxy = _section(raw, "litellm", proxy_defaults, env)
    identity = raw.get("identity", {})
    if not isinstance(identity, dict):
        raise ConfigError("identity: expected a mapping")
    _check_keys(identity, ("personas", "projects"), "identity")
    legacy = _read_yaml(legacy_config, legacy=True) if legacy_config is not None else {}

    initial = _number(proxy["backoff_initial_seconds"], "litellm.backoff_initial_seconds", 0, 60, kind=float)
    maximum = _number(proxy["backoff_max_seconds"], "litellm.backoff_max_seconds", initial, 60, kind=float)
    offline = _choice(proxy["offline"], "litellm.offline", ("fail", "read_cache"))
    ttl = _number(proxy["cache_ttl_seconds"], "litellm.cache_ttl_seconds", 0, 86_400)
    if offline == "read_cache" and ttl == 0:
        raise ConfigError("litellm.cache_ttl_seconds: must be positive with read_cache")

    return AutolearnConfig(
        memory=MemoryConfig(
            backend=memory_backend,
            scope=_choice(memory["scope"], "memory.scope", ("user", "team")),
            conflict_strategy=_choice(
                memory["conflict_strategy"], "memory.conflict_strategy", ("immutable_events",),
            ),
        ),
        skills=SkillsConfig(backend=_choice(skills["backend"], "skills.backend", ("local", "litellm"))),
        litellm=LiteLLMConfig(
            base_url=validate_litellm_origin(proxy["base_url"]),
            storage_key_ref=_secret_ref(proxy["storage_key_ref"], "storage"),
            model_key_ref=_secret_ref(proxy["model_key_ref"], "model"),
            connect_timeout_seconds=_number(
                proxy["connect_timeout_seconds"], "litellm.connect_timeout_seconds", 0.1, 60, kind=float,
            ),
            read_timeout_seconds=_number(
                proxy["read_timeout_seconds"], "litellm.read_timeout_seconds", 0.1, 120, kind=float,
            ),
            deadline_seconds=_number(
                proxy["deadline_seconds"], "litellm.deadline_seconds", 1, 3600, kind=float,
            ),
            max_retries=_number(proxy["max_retries"], "litellm.max_retries", 0, 5),
            backoff_initial_seconds=initial,
            backoff_max_seconds=maximum,
            offline=offline,
            cache_ttl_seconds=ttl,
        ),
        identity=IdentityConfig(
            personas=_identity_map(identity.get("personas", {}), "identity.personas"),
            projects=_identity_map(identity.get("projects", {}), "identity.projects"),
        ),
        budgets=_budgets(raw, legacy, env, memory_backend),
        decisions=_decisions(raw, env),
    )
