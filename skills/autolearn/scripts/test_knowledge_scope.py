"""A07 knowledge-scope boundary tests.

Pins the two structural guarantees of docs/designs/litellm-integration/knowledge-scope.md:

1. Memory-family commands (memory/user/retention) in litellm mode write only
   through the remote backend and never create or touch local registry stores
   (no double storage; the legacy flat files stay untouched).
2. Local knowledge families (observations log, proposals) keep working on local
   files in litellm mode and never contact the backend.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_litellm_memory import KEY_ENV, make_backend  # noqa: F401


@pytest.fixture
def litellm_mode(make_backend, tmp_path, monkeypatch):
    proxy, _ = make_backend
    settings = tmp_path / "litellm.yaml"
    settings.write_text(
        "memory: {backend: litellm}\n"
        "identity: {personas: {default: personal}, projects: {work: default}}\n"
        "litellm:\n"
        f"  base_url: http://127.0.0.1:{proxy.server_port}\n"
        f"  storage_key_ref: env:{KEY_ENV}\n"
        "  max_retries: 0\n"
    )
    monkeypatch.delenv("AUTOLEARN_SYNC_API_KEY", raising=False)
    monkeypatch.setenv("AUTOLEARN_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_PROJECT_NAME", "work")
    cli = Path(__file__).with_name("autolearn.py")

    def run(*args):
        return subprocess.run([sys.executable, cli, *args], capture_output=True, text=True, check=False)

    return proxy, run


def test_memory_family_commands_never_touch_local_stores(litellm_mode, tmp_path):
    proxy, run = litellm_mode
    legacy = tmp_path / "memory.md"
    legacy.write_text("- Local only, keep untouched\n")

    assert run("memory", "add", "Project rule").returncode == 0
    assert run("user", "add", "Prefers concise replies").returncode == 0
    assert run("memory", "strengthen", "project rule").returncode == 0
    assert run("retention", "score").returncode == 0
    assert run("memory", "weaken", "project rule").returncode == 0

    # Single authority: nothing local was initialized or written.
    assert not (tmp_path / "personas").exists()
    assert list(tmp_path.rglob("memories.jsonl")) == []
    assert legacy.read_text() == "- Local only, keep untouched\n"

    # Everything landed remotely: two base rows, plus causal event rows. Event
    # rows carry an empty value on purpose; the change lives in the metadata.
    base_rows = {key: row for key, row in proxy.rows.items() if "/evt/" not in key}
    assert {row["value"] for row in base_rows.values()} == {
        "Project rule", "Prefers concise replies"
    }
    # Base rows are never rewritten; the consolidated state comes from events.
    events = [row["metadata"]["record"] for key, row in proxy.rows.items() if "/evt/" in key]
    assert any(event.get("day") for event in events)
    changed_fields = [event.get("fields", {}) for event in events]
    assert any("reinforcements" in fields for fields in changed_fields)
    assert any("retention_score" in fields for fields in changed_fields)

    # Weaken's causal event is materialized: the reinforcement list is empty
    # again, so the strengths view has nothing to report.
    assert "No reinforcement data yet" in run("memory", "strengths").stdout

    listed = run("memory", "list").stdout
    assert "Project rule" in listed
    assert "Prefers concise replies" in run("user", "list").stdout


def test_local_knowledge_families_stay_local_in_litellm_mode(litellm_mode, tmp_path):
    proxy, run = litellm_mode

    result = run("log", "review-complete", "--observations", "1", "--memory-updated")
    assert result.returncode == 0, result.stderr
    observations = tmp_path / "personas" / "default" / "observations.jsonl"
    assert observations.exists()
    entry = json.loads(observations.read_text().splitlines()[0])
    assert entry["type"] == "review_complete"
    assert entry["observations"] == 1 and entry["memory_updated"] is True

    result = run("proposals", "list")
    assert result.returncode == 0, result.stderr
    assert "No proposals" in result.stdout

    # Local families never open a backend connection, and the backend stays
    # empty: no memory-family command ran in this test.
    assert proxy.calls == []
    assert not proxy.rows
    assert list(tmp_path.rglob("memories.jsonl")) == []
