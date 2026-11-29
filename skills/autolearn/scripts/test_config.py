import traceback

import pytest

from config import ConfigError, load_config


def write_config(home, text):
    home.mkdir(parents=True, exist_ok=True)
    (home / "litellm.yaml").write_text(text, encoding="utf-8")


def test_local_defaults_do_not_create_files(tmp_path):
    home = tmp_path / "absent"
    config = load_config(home, environ={})
    assert (config.memory.backend, config.skills.backend) == ("local", "local")
    assert config.memory.scope == "user"
    assert config.memory.conflict_strategy == "immutable_events"
    assert config.litellm.base_url is None
    assert (config.litellm.storage_key_ref, config.litellm.model_key_ref) == (None, None)
    assert config.litellm.connect_timeout_seconds == 5
    assert config.litellm.read_timeout_seconds == 30
    assert config.litellm.max_retries == 2
    assert config.litellm.offline == "fail"
    assert config.litellm.cache_ttl_seconds == 0
    assert config.budgets.context_budget_chars == 3000
    assert config.budgets.max_reviews_per_day == 60
    assert config.budgets.max_skill_changes_per_review == 1
    assert config.decisions.enabled is False
    assert config.decisions.model is None
    assert config.decisions.base_url is None
    assert config.decisions.key_ref is None
    assert config.decisions.timeout_seconds == 10
    assert config.decisions.max_questions == 4
    assert config.decisions.context_budget_tokens == 4000
    assert config.decisions.question_budget_tokens == 1000
    assert config.decisions.max_calls_per_run == 1
    assert config.decisions.max_calls_per_day == 20
    assert not home.exists()


def test_precedence_and_legacy_flat_keys(tmp_path):
    persona = tmp_path / "personas" / "work"
    persona.mkdir(parents=True)
    legacy = persona / "config.yaml"
    legacy.write_text(
        "review_threshold: 7\nmax_reviews_per_day: 30\ncontext_budget_chars: 2200\n"
        "stale_after_days: 0\nthird_party_setting: true\n",
        encoding="utf-8",
    )
    write_config(tmp_path, """
memory: {backend: litellm, scope: team, conflict_strategy: immutable_events}
budgets: {context_budget_chars: 2700}
litellm: {base_url: 'https://proxy.example/'}
identity:
  personas: {work: persona-123}
  projects: {my-project: work}
""")
    config = load_config(
        legacy_config=legacy,
        environ={
            "AUTOLEARN_HOME": str(tmp_path),
            "AUTOLEARN_MEMORY_BACKEND": "local",
            "AUTOLEARN_LITELLM_BASE_URL": "https://other.example",
            "AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY": "20",
            "AUTOLEARN_LITELLM_CONNECT_TIMEOUT_SECONDS": "0.5",
            "AUTOLEARN_SYNC_API_KEY": "unrelated",
        },
    )
    assert config.memory.backend == "local"
    assert config.memory.scope == "team"
    assert config.memory.conflict_strategy == "immutable_events"
    assert config.litellm.base_url == "https://other.example"
    assert config.litellm.storage_key_ref is None
    assert config.budgets.context_budget_chars == 2700
    assert config.budgets.review_threshold == 7
    assert config.budgets.max_reviews_per_day == 20
    assert config.litellm.connect_timeout_seconds == 0.5
    assert config.identity.personas["work"] == "persona-123"
    assert config.identity.projects["my-project"] == "work"
    assert "stale_after_days: 0" in legacy.read_text(encoding="utf-8")


def test_legacy_values_outside_the_typed_schema_do_not_block_local_calls(tmp_path):
    legacy = tmp_path / "config.yaml"
    legacy.write_text("min_interval_ms: -1\ncontext_budget_chars: 2200\n", encoding="utf-8")
    config = load_config(tmp_path, legacy_config=legacy, environ={})
    assert config.budgets.min_interval_ms == 180_000
    assert config.budgets.context_budget_chars == 2200
    assert legacy.read_text(encoding="utf-8").startswith("min_interval_ms: -1\n")


@pytest.mark.parametrize(("text", "field"), [
    ("memory: {backend: unknown}", "memory.backend"),
    ("memory: {scope: public}", "memory.scope"),
    ("memory: {conflict_strategy: last_writer_wins}", "memory.conflict_strategy"),
    ("skills: {backend: false}", "skills.backend"),
    ("budgets: {review_threshold: true}", "budgets.review_threshold"),
    ("budgets: {review_threshold: '5'}", "budgets.review_threshold"),
    ("budgets: {context_budget_chars: 0}", "budgets.context_budget_chars"),
    ("budgets: {max_skill_changes_per_review: 2}", "budgets.max_skill_changes_per_review"),
    ("litellm: {connect_timeout_seconds: .nan}", "litellm.connect_timeout_seconds"),
    ("litellm: {max_retries: -1}", "litellm.max_retries"),
    ("litellm: {backoff_initial_seconds: 3, backoff_max_seconds: 2}", "backoff_max_seconds"),
    ("litellm: {offline: read_cache}", "cache_ttl_seconds"),
    ("litellm: {base_url: 'https://example.com/v1'}", "litellm.base_url"),
    ("litellm: {base_url: 'https://user:pass@example.com'}", "litellm.base_url"),
    ("litellm: {base_url: 'https://example.com:0'}", "litellm.base_url"),
    ("litellm: {base_url: 'http://example.com'}", "litellm.base_url"),
    ("litellm: {base_url: 'https://example.com?'}", "litellm.base_url"),
    ("litellm: {base_url: 'https://example..com'}", "litellm.base_url"),
    ("litellm: {base_url: 'https://[::1]text'}", "litellm.base_url"),
    ("decisions: {enabled: 'true'}", "decisions.enabled"),
    ("decisions: {enabled: 1}", "decisions.enabled"),
    ("decisions: {model: ''}", "decisions.model"),
    ("decisions: {model: 7}", "decisions.model"),
    ("decisions: {base_url: 'http://example.com'}", "decisions.base_url"),
    ("decisions: {base_url: 'https://example.com/v1'}", "decisions.base_url"),
    ("decisions: {key_ref: 'env:AUTOLEARN_LITELLM_STORAGE_KEY'}", "decisions.key_ref"),
    ("decisions: {key_ref: 'raw-secret'}", "decisions.key_ref"),
    ("decisions: {timeout_seconds: 0}", "decisions.timeout_seconds"),
    ("decisions: {max_questions: 0}", "decisions.max_questions"),
    ("decisions: {max_questions: 129}", "decisions.max_questions"),
    ("decisions: {context_budget_tokens: 0}", "decisions.context_budget_tokens"),
    ("decisions: {context_budget_tokens: 1000, question_budget_tokens: 2000}",
     "question_budget_tokens"),
    ("decisions: {max_calls_per_run: -1}", "decisions.max_calls_per_run"),
    ("decisions: {max_calls_per_day: 10001}", "decisions.max_calls_per_day"),
    ("decisions: {unexpected: true}", "decisions: unknown key"),
    ("decisions: {enabled: true, enabled: false}", "duplicate"),
    ("identity: {projects: {'/home/project': work}}", "identity.projects"),
    ("identity: {personas: {work: '../other'}}", "identity.personas"),
    ("identity: {projects: {project: 'C:\\work'}}", "identity.projects"),
    ("memory: {backend: local, backend: litellm}", "duplicate"),
    ("unexpected: true", "unknown key"),
    ("skills: {approval: auto}", "skills: unknown key"),
    ("memory: null", "memory: expected a mapping"),
    ("[]", "litellm.yaml: expected a mapping"),
])
def test_invalid_configuration(tmp_path, text, field):
    write_config(tmp_path, text)
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path, environ={})
    assert field in str(exc.value)


def test_decisions_configuration_and_inference_secret_separation(tmp_path):
    key_name = "AUTOLEARN_INFERENCE_KEY"
    write_config(tmp_path, f"""
decisions:
  enabled: true
  model: synthetic-decision-alias
  base_url: 'http://127.0.0.1:4000/'
  key_ref: env:{key_name}
  timeout_seconds: 4
  max_questions: 3
  context_budget_tokens: 3000
  question_budget_tokens: 800
  max_calls_per_run: 2
  max_calls_per_day: 5
""")
    config = load_config(tmp_path, environ={
        "AUTOLEARN_DECISIONS_MODEL": "other-alias",
        "AUTOLEARN_DECISIONS_MAX_QUESTIONS": "2",
    })
    decisions = config.decisions
    assert decisions.enabled is True
    assert decisions.model == "other-alias"
    assert decisions.base_url == "http://127.0.0.1:4000"
    assert decisions.timeout_seconds == 4
    assert decisions.max_questions == 2
    assert decisions.context_budget_tokens == 3000
    assert decisions.question_budget_tokens == 800
    assert decisions.max_calls_per_run == 2
    assert decisions.max_calls_per_day == 5
    assert decisions.key_ref.resolve({key_name: "synthetic-inference"}).reveal() == (
        "synthetic-inference"
    )
    assert key_name not in repr(decisions.key_ref)
    assert "synthetic-inference" not in repr(decisions)


def test_read_cache_policy_with_explicit_ttl_and_loopback_origin(tmp_path):
    write_config(tmp_path, """
litellm:
  base_url: 'http://[::1]:4000/'
  offline: read_cache
  cache_ttl_seconds: 60
""")
    config = load_config(tmp_path, environ={})
    assert config.litellm.base_url == "http://[::1]:4000"
    assert config.litellm.offline == "read_cache"
    assert config.litellm.cache_ttl_seconds == 60


def test_empty_environment_override_is_an_error(tmp_path):
    with pytest.raises(ConfigError, match="skills.backend"):
        load_config(tmp_path, environ={"AUTOLEARN_SKILLS_BACKEND": ""})


def test_secret_reference_resolution_is_separate_and_redacted(tmp_path, caplog, capsys):
    storage = "AUTOLEARN_LITELLM_STORAGE_KEY_FAKE"
    model = "AUTOLEARN_LITELLM_MODEL_KEY_FAKE"
    write_config(tmp_path, f"""
litellm:
  storage_key_ref: env:{storage}
  model_key_ref: env:AUTOLEARN_LITELLM_MODEL_KEY_UNUSED
""")
    config = load_config(tmp_path, environ={"AUTOLEARN_LITELLM_MODEL_KEY_REF": f"env:{model}"})
    storage_ref = config.litellm.storage_key_ref
    model_ref = config.litellm.model_key_ref
    assert storage_ref.resolve({model: "model-fake"}) is None
    assert storage_ref.resolve({storage: "  "}) is None
    assert storage_ref.resolve({storage: "fake\nheader"}) is None
    assert storage_ref.resolve({storage: "storage-fake"}).reveal() == "storage-fake"
    resolved = model_ref.resolve({model: "model-fake"})
    assert resolved.reveal() == "model-fake"
    shown = repr((config, storage_ref, model_ref, resolved))
    assert storage not in shown and model not in shown and "model-fake" not in shown
    assert not caplog.records
    assert not capsys.readouterr().err


@pytest.mark.parametrize("text", [
    "litellm: {storage_key_ref: 'raw-secret-DO-NOT-SHOW'}",
    "litellm: {storage_key_ref: 'env:AUTOLEARN_LITELLM_MODEL_KEY_DO_NOT_SHOW'}",
    "litellm: {storage_key_ref: 'env:AUTOLEARN_LITELLM_STORAGE_KEY_MASTER_DO_NOT_SHOW'}",
    "litellm: {model_key_ref: 'env:LITELLM_MASTER_KEY_DO_NOT_SHOW'}",
    "litellm: {admin_key_DO_NOT_SHOW: 'raw-secret-DO-NOT-SHOW'}",
    "litellm: {storage_key_ref: 'raw-secret-DO-NOT-SHOW'} trailing",
    "litellm: {storage_key_ref: 'raw-secret-DO-NOT-SHOW', storage_key_ref: null}",
])
def test_invalid_secret_inputs_are_absent_even_from_exception_chain(tmp_path, text):
    write_config(tmp_path, text)
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path, environ={})
    rendered = "".join(traceback.format_exception(exc.value))
    assert "DO_NOT_SHOW" not in rendered
    assert "DO-NOT-SHOW" not in rendered
    assert exc.value.__context__ is None
