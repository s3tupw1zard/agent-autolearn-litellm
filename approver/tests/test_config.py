from __future__ import annotations

import pytest

from approver.allowlist import load_allowlist
from approver.advisor import NullAdvisor, build_advisor
from approver.config import (
    ConfigError,
    SecretRef,
    load_settings,
    validate_credentials,
    with_overrides,
)
from approver.state import StateStore


BASE_ENV = {
    "APPROVER_LITELLM_BASE_URL": "https://litellm.example.invalid",
    "APPROVER_LITELLM_ADMIN_KEY": "admin-value",
    "APPROVER_LITELLM_SUBMITTER_KEY": "submitter-value",
}


def test_secret_reference_is_redacted() -> None:
    ref = SecretRef("APPROVER_LITELLM_ADMIN_KEY")
    assert str(ref) == "env:APPROVER_LITELLM_ADMIN_KEY"
    assert "admin-value" not in repr(ref)
    assert ref.resolve({"APPROVER_LITELLM_ADMIN_KEY": "secret"}) == "secret"
    assert ref.resolve({}) is None


def test_load_settings_does_not_resolve_credentials(tmp_path) -> None:
    settings = load_settings(environ=BASE_ENV, base_dir=tmp_path)
    assert settings.base_url == "https://litellm.example.invalid"
    assert settings.state_path == tmp_path / "approver-state.json"
    assert settings.max_concurrency == 4
    assert settings.llm_enabled is False


@pytest.mark.parametrize(
    "base_url",
    [
        "http://example.com",
        "https://user:pass@example.com",
        "https://example.com/path",
        "https://example.com?query=1",
        "ftp://example.com",
        "https://example.com:notaport",
    ],
)
def test_load_settings_rejects_unsafe_origins(tmp_path, base_url: str) -> None:
    env = {**BASE_ENV, "APPROVER_LITELLM_BASE_URL": base_url}
    with pytest.raises(ConfigError):
        load_settings(environ=env, base_dir=tmp_path)


def test_loopback_http_is_allowed(tmp_path) -> None:
    settings = load_settings(
        environ={**BASE_ENV, "APPROVER_LITELLM_BASE_URL": "http://127.0.0.1:4000"},
        base_dir=tmp_path,
    )
    assert settings.base_url == "http://127.0.0.1:4000"


def test_admin_reference_must_not_use_agent_namespace(tmp_path) -> None:
    env = {
        **BASE_ENV,
        "APPROVER_LITELLM_ADMIN_KEY_REF": "env:AUTOLEARN_LITELLM_ADMIN_KEY",
    }
    with pytest.raises(ConfigError):
        load_settings(environ=env, base_dir=tmp_path)


def test_admin_and_submitter_references_must_differ(tmp_path) -> None:
    env = {
        **BASE_ENV,
        "APPROVER_LITELLM_ADMIN_KEY_REF": "env:SAME_KEY",
        "APPROVER_LITELLM_SUBMITTER_KEY_REF": "env:SAME_KEY",
    }
    with pytest.raises(ConfigError):
        load_settings(environ=env, base_dir=tmp_path)


def test_validate_credentials_requires_both_and_rejects_equal(tmp_path) -> None:
    settings = load_settings(environ=BASE_ENV, base_dir=tmp_path)
    with pytest.raises(ConfigError):
        validate_credentials(settings, {})
    with pytest.raises(ConfigError):
        validate_credentials(
            settings,
            {
                "APPROVER_LITELLM_ADMIN_KEY": "same",
                "APPROVER_LITELLM_SUBMITTER_KEY": "same",
            },
        )
    validate_credentials(settings, BASE_ENV)


def test_overrides_are_bounded(tmp_path) -> None:
    settings = load_settings(environ=BASE_ENV, base_dir=tmp_path)
    assert with_overrides(settings, max_concurrency=2).max_concurrency == 2
    with pytest.raises(ConfigError):
        with_overrides(settings, max_concurrency=0)
    with pytest.raises(ConfigError):
        with_overrides(settings, max_submissions=1001)


def test_allowlist_is_empty_by_default_and_rejects_bad_entries(tmp_path) -> None:
    path = tmp_path / "allowlist.txt"
    path.write_text("# comment\n\n", encoding="utf-8")
    assert load_allowlist(path) == frozenset()
    path.write_text("example-skill\n", encoding="utf-8")
    assert load_allowlist(path) == frozenset({"example-skill"})
    path.write_text("Not A Slug\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_allowlist(path)
    with pytest.raises(ConfigError):
        load_allowlist(tmp_path / "missing.txt")


def test_corrupt_state_fails_closed(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        StateStore(path)


def test_advisor_is_off_by_default_and_fails_closed_when_enabled(tmp_path) -> None:
    settings = load_settings(environ=BASE_ENV, base_dir=tmp_path)
    assert isinstance(build_advisor(settings), NullAdvisor)
    enabled = load_settings(
        environ={**BASE_ENV, "APPROVER_LLM_ENABLED": "true"}, base_dir=tmp_path
    )
    with pytest.raises(ConfigError):
        build_advisor(enabled)
