"""A11 learning-lifecycle tests.

Pins the guarantees of docs/designs/litellm-integration/learning-lifecycle.md:

1. Local mode keeps its existing learning behavior (skills, proposals, AGENTS.md).
2. LiteLLM mode requires cross-session recurrence before a skill is created and
   routes one-off patterns to memory instead of a skill.
3. A LiteLLM run creates at most ``max_skill_changes_per_review`` skills.
4. LiteLLM mode records AGENTS.md escalations as proposals and never writes the
   file; local mode still writes it.
5. An unconfigured remote backend fails closed without creating local stores.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import autolearn
import learning_policy
import proposer

REQUEST = "please run the project test suite before committing changes"


# ---------------------------------------------------------------------------
# helpers / fixtures
# ---------------------------------------------------------------------------

def _search_db(persona: Path, sessions: dict[str, str]) -> None:
    persona.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(persona / "search.db")
    conn.execute(
        "CREATE TABLE session_text_content("
        "rowid INTEGER PRIMARY KEY, session_id TEXT NOT NULL, message_id TEXT NOT NULL, "
        "role TEXT NOT NULL, text TEXT NOT NULL, project TEXT NOT NULL DEFAULT '', "
        "timestamp INTEGER NOT NULL);"
    )
    for rid, (sid, text) in enumerate(sessions.items()):
        conn.execute(
            "INSERT INTO session_text_content(rowid, session_id, message_id, role, text, project, timestamp) "
            "VALUES (?,?,?,?,?,?,?)",
            [rid, sid, f"{sid}-m0", "user", text, "", rid],
        )
    conn.commit()
    conn.close()


class FakeSkills:
    """Minimal remote skills backend for lifecycle unit tests."""

    is_local = False
    last_mutation: dict = {}

    def __init__(self):
        self.created: list[tuple[str, str]] = []
        self.usage: dict = {}

    def create(self, name: str, content: str) -> None:
        self.created.append((name, content))

    def load_usage(self) -> dict:
        return dict(self.usage)

    def save_usage(self, data: dict) -> None:
        self.usage = dict(data)


def _patch_paths(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "autolearn"
    persona = home / "personas" / "default"
    monkeypatch.setattr(autolearn, "DATA_HOME", home)
    monkeypatch.setattr(autolearn, "PERSONAS_DIR", home / "personas")
    monkeypatch.setattr(autolearn, "ACTIVE_PERSONA_DIR", persona)
    monkeypatch.setattr(autolearn, "CONFIG_FILE", persona / "config.yaml")
    monkeypatch.setattr(autolearn, "SKILLS_DIR", persona / "skills")
    monkeypatch.setattr(autolearn, "ARCHIVE_DIR", persona / "skills" / ".archive")
    monkeypatch.setattr(autolearn, "USAGE_FILE", persona / "skills" / ".usage.json")
    monkeypatch.setattr(autolearn, "REGISTRY_FILE", home / ".persona_registry.json")
    monkeypatch.setattr(autolearn, "AGENTS_SKILLS_DIR", tmp_path / "agents-skills")
    monkeypatch.setenv("AUTOLEARN_HOME", str(home))
    return persona


def _remote_config(*, max_skill_changes: int = 1):
    return SimpleNamespace(
        skills=SimpleNamespace(backend="litellm"),
        memory=SimpleNamespace(backend="litellm"),
        budgets=SimpleNamespace(max_skill_changes_per_review=max_skill_changes),
    )


def _local_config():
    return SimpleNamespace(
        skills=SimpleNamespace(backend="local"),
        memory=SimpleNamespace(backend="local"),
        budgets=SimpleNamespace(max_skill_changes_per_review=1),
    )


def _args(**kwargs):
    defaults = {"patterns": "", "recurrence_evidence": ""}
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _write_proposals(persona: Path, proposals: list[dict]) -> None:
    persona.mkdir(parents=True, exist_ok=True)
    proposer._save(persona, {p["id"]: p for p in proposals})


def _add_resolution(persona: Path, n_sessions: int) -> None:
    idx = proposer.outcomes.OutcomeIndex(
        persona / "outcomes.db", persona / "opencode.db")
    for i in range(n_sessions):
        idx.conn.execute(
            "INSERT INTO tool_outcome(part_id, session_id, message_id, seq, time_created, "
            "tool, status, skill_name, input_json, output_peek, gt_strength) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [f"p{i}", f"s{i}", f"p{i}-m", 10 + i, 10 + i, "bash", "completed", None,
             json.dumps({"command": "uv run pytest"}), "", 1],
        )
    idx.conn.commit()
    idx.close()


def _proposal(pid: str, summary: str) -> dict:
    return {
        "id": pid,
        "request_summary": summary,
        "common_resolution": "uv run pytest",
        "sessions_count": 3,
        "status": "pending",
        "verified": True,
    }


# ---------------------------------------------------------------------------
# deterministic policy
# ---------------------------------------------------------------------------

def test_policy_one_off_is_memory():
    decision = learning_policy.decide_skill(signal=REQUEST, sessions_count=1)
    assert decision["decision"] == "memory"
    assert decision["threshold"] == 3
    assert "below the 3-session threshold" in decision["rationale"]


def test_policy_threshold_creates_skill():
    decision = learning_policy.decide_skill(signal=REQUEST, sessions_count=3)
    assert decision["decision"] == "skill"


def test_policy_existing_skill_is_patched():
    decision = learning_policy.decide_skill(
        signal=REQUEST, sessions_count=5, existing_skill="run-tests")
    assert decision["decision"] == "patch"
    assert "run-tests" in decision["rationale"]


def test_append_decision_has_no_model_calls(tmp_path):
    record = learning_policy.decide_skill(signal=REQUEST, sessions_count=1)
    path = learning_policy.append_decision(
        tmp_path, record, source="review", skill="candidate")
    entry = json.loads(path.read_text().splitlines()[0])
    assert entry["decision"] == "memory"
    assert entry["source"] == "review"
    assert entry["skill"] == "candidate"
    assert entry["recorded_at"]


# ---------------------------------------------------------------------------
# proposals: one-off vs recurring
# ---------------------------------------------------------------------------

def test_one_off_pattern_stages_no_proposal(tmp_path):
    persona = tmp_path / "persona"
    _search_db(persona, {"s0": REQUEST, "s1": REQUEST})
    summary = proposer.scan(persona, config={"proposer_min_sessions": 3})
    assert summary["new"] == 0
    assert proposer._load(persona) == {}
    assert proposer.is_recurrent(
        persona, REQUEST, config={"proposer_min_sessions": 3}
    )["recurrent"] is False


def test_recurring_pattern_becomes_skill_candidate(tmp_path):
    persona = tmp_path / "persona"
    _search_db(persona, {f"s{i}": REQUEST for i in range(3)})
    _add_resolution(persona, 3)
    summary = proposer.scan(persona, config={"proposer_min_sessions": 3})
    assert summary["new"] == 1
    proposal = next(iter(proposer._load(persona).values()))
    assert proposal["sessions_count"] == 3
    decision = learning_policy.decide_skill(
        signal=REQUEST, sessions_count=proposal["sessions_count"])
    assert decision["decision"] == "skill"


# ---------------------------------------------------------------------------
# skill create: local unchanged, LiteLLM gated
# ---------------------------------------------------------------------------

def test_local_skill_create_is_unchanged(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(autolearn, "backend_config", lambda: _local_config())

    autolearn.cmd_skill_create(_args(name="local-skill", description="Local skill"))

    assert (persona / "skills" / "local-skill" / "SKILL.md").exists()
    assert not (persona / learning_policy.DECISIONS_FILE).exists()


def test_local_skill_create_ignores_evidence_flag(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(autolearn, "backend_config", lambda: _local_config())

    autolearn.cmd_skill_create(
        _args(name="one-off-local", description="One-off local",
              recurrence_evidence="never seen before"))

    assert (persona / "skills" / "one-off-local" / "SKILL.md").exists()
    assert not (persona / learning_policy.DECISIONS_FILE).exists()


def test_litellm_skill_create_requires_evidence(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    backend = FakeSkills()
    monkeypatch.setattr(autolearn, "backend_config", lambda: _remote_config())
    monkeypatch.setattr(autolearn, "skills_backend", lambda config=None: backend)

    with pytest.raises(SystemExit) as exc:
        autolearn.cmd_skill_create(_args(name="no-evidence", description="d"))

    assert exc.value.code == 1
    assert backend.created == []
    assert not (persona / learning_policy.DECISIONS_FILE).exists()


def test_litellm_one_off_skill_is_rejected_as_memory(monkeypatch, tmp_path, capsys):
    persona = _patch_paths(monkeypatch, tmp_path)
    _search_db(persona, {"s0": REQUEST, "s1": REQUEST})
    backend = FakeSkills()
    monkeypatch.setattr(autolearn, "backend_config", lambda: _remote_config())
    monkeypatch.setattr(autolearn, "skills_backend", lambda config=None: backend)

    with pytest.raises(SystemExit) as exc:
        autolearn.cmd_skill_create(
            _args(name="one-off", description="One-off", recurrence_evidence=REQUEST))

    assert exc.value.code == 1
    assert backend.created == []
    assert "memory add" in capsys.readouterr().err
    decisions = [
        json.loads(line) for line in
        (persona / learning_policy.DECISIONS_FILE).read_text().splitlines()
    ]
    assert decisions[-1]["decision"] == "memory"
    assert decisions[-1]["sessions_count"] == 2


def test_litellm_recurrent_skill_is_created_and_recorded(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    _search_db(persona, {f"s{i}": REQUEST for i in range(3)})
    backend = FakeSkills()
    monkeypatch.setattr(autolearn, "backend_config", lambda: _remote_config())
    monkeypatch.setattr(autolearn, "skills_backend", lambda config=None: backend)

    autolearn.cmd_skill_create(
        _args(name="recurrent", description="Recurrent", recurrence_evidence=REQUEST))

    assert [name for name, _ in backend.created] == ["recurrent"]
    decisions = [
        json.loads(line) for line in
        (persona / learning_policy.DECISIONS_FILE).read_text().splitlines()
    ]
    assert decisions[-1]["decision"] == "skill"
    assert decisions[-1]["sessions_count"] == 3
    assert backend.usage["recurrent"]["created_by"] == "autolearn"


# ---------------------------------------------------------------------------
# promotion budget
# ---------------------------------------------------------------------------

def test_litellm_promotion_caps_skills_per_run(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    _write_proposals(persona, [
        _proposal("p1", "alpha workflow pattern"),
        _proposal("p2", "beta workflow pattern"),
    ])
    backend = FakeSkills()
    monkeypatch.setattr(autolearn, "backend_config", lambda: _remote_config())
    monkeypatch.setattr(autolearn, "skills_backend", lambda config=None: backend)

    result = autolearn.promote_proposals()

    assert len(result["created"]) == 1
    assert len(result["deferred"]) == 1
    assert len(backend.created) == 1
    statuses = {p["status"] for p in proposer._load(persona).values()}
    assert statuses == {"promoted", "pending"}
    decisions = [
        json.loads(line) for line in
        (persona / learning_policy.DECISIONS_FILE).read_text().splitlines()
    ]
    assert [d["decision"] for d in decisions] == ["skill"]


def test_local_promotion_is_uncapped(monkeypatch, tmp_path):
    persona = _patch_paths(monkeypatch, tmp_path)
    _write_proposals(persona, [
        _proposal("p1", "alpha local pattern"),
        _proposal("p2", "beta local pattern"),
    ])
    monkeypatch.setattr(autolearn, "backend_config", lambda: _local_config())

    result = autolearn.promote_proposals()

    assert len(result["created"]) == 2
    assert result["deferred"] == []
    assert (persona / "skills" / "alpha-local-pattern" / "SKILL.md").exists()
    assert (persona / "skills" / "beta-local-pattern" / "SKILL.md").exists()
    assert not (persona / learning_policy.DECISIONS_FILE).exists()


# ---------------------------------------------------------------------------
# AGENTS.md: local write vs LiteLLM proposal only
# ---------------------------------------------------------------------------

@pytest.fixture
def improve_module():
    """Import improve.py with a tiny FileLock stand-in when filelock is absent."""
    try:
        import filelock  # noqa: F401
    except ImportError:
        stub = types.ModuleType("filelock")

        class FileLock:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        stub.FileLock = FileLock
        sys.modules["filelock"] = stub
    import improve
    return improve


def _observe_twice(improve, project: str = "demo") -> None:
    for _ in range(2):
        improve.cmd_observe(SimpleNamespace(
            rule="Always run the test suite before committing.",
            project=project, domain="general", context=None,
            explicit_scope=None))


def test_local_escalation_writes_agents_md(improve_module, monkeypatch, tmp_path):
    home = tmp_path / "improve"
    agents = tmp_path / "AGENTS.md"
    monkeypatch.setattr(improve_module, "DATA_HOME", home)
    monkeypatch.setattr(improve_module, "RULES_FILE", home / "rules.yaml")
    monkeypatch.setattr(improve_module, "LOCK_FILE", home / "rules.yaml.lock")
    monkeypatch.setenv("AUTOLEARN_HOME", str(tmp_path / "no-litellm-config"))
    monkeypatch.setenv("AGENT_PROJECT_AGENTS_MD", str(agents))

    _observe_twice(improve_module)
    improve_module.cmd_escalate(SimpleNamespace(dry_run=False, apply=True))

    assert agents.exists()
    assert "Always run the test suite" in agents.read_text()


def test_litellm_escalation_is_proposal_only(improve_module, monkeypatch, tmp_path):
    home = tmp_path / "improve"
    agents = tmp_path / "AGENTS.md"
    autolearn_home = tmp_path / "autolearn-home"
    autolearn_home.mkdir()
    (autolearn_home / "litellm.yaml").write_text(
        "memory: {backend: litellm}\n"
        "identity: {personas: {default: personal}, projects: {work: default}}\n"
        "litellm:\n"
        "  base_url: http://127.0.0.1:9\n"
        "  storage_key_ref: env:AUTOLEARN_LITELLM_STORAGE_KEY\n"
        "  max_retries: 0\n"
    )
    monkeypatch.setattr(improve_module, "DATA_HOME", home)
    monkeypatch.setattr(improve_module, "RULES_FILE", home / "rules.yaml")
    monkeypatch.setattr(improve_module, "LOCK_FILE", home / "rules.yaml.lock")
    monkeypatch.setenv("AUTOLEARN_HOME", str(autolearn_home))
    monkeypatch.setenv("AGENT_PROJECT_AGENTS_MD", str(agents))

    _observe_twice(improve_module)
    improve_module.cmd_escalate(SimpleNamespace(dry_run=False, apply=True))

    assert not agents.exists()
    import yaml
    data = yaml.safe_load((home / "rules.yaml").read_text())
    rule = data["rules"][0]
    assert rule["proposal_only"] is True
    assert rule["written_to"] == []
    assert rule["escalation"] == "local"


# ---------------------------------------------------------------------------
# fail-closed remote configuration
# ---------------------------------------------------------------------------

def _run_cli(tmp_path: Path, *args: str):
    import subprocess
    env = {
        "PATH": "/usr/bin:/bin",
        "AUTOLEARN_HOME": str(tmp_path),
        "AGENT_PROJECT_NAME": "work",
    }
    return subprocess.run(
        [sys.executable, str(Path(__file__).with_name("autolearn.py")), *args],
        env=env, capture_output=True, text=True, check=False)


def test_unconfigured_litellm_memory_never_writes_locally(tmp_path):
    (tmp_path / "litellm.yaml").write_text(
        "memory: {backend: litellm}\n"
        "identity: {personas: {default: personal}, projects: {work: default}}\n"
        "litellm: {max_retries: 0}\n"
    )

    result = _run_cli(tmp_path, "memory", "add", "Project rule")

    assert result.returncode == 1
    assert "memory LiteLLM backend not configured" in result.stderr
    assert not (tmp_path / "personas").exists()


def test_unconfigured_litellm_skills_never_write_locally(tmp_path):
    (tmp_path / "litellm.yaml").write_text(
        "skills: {backend: litellm}\n"
        "identity: {personas: {default: personal}, projects: {work: default}}\n"
        "litellm: {max_retries: 0}\n"
    )

    result = _run_cli(
        tmp_path, "skill", "create", "demo", "Demo", "--recurrence-evidence", REQUEST)

    assert result.returncode == 1
    assert "skills LiteLLM backend not configured" in result.stderr
    assert not (tmp_path / "personas").exists()
