"""A06 migration and offline replay against the A04 loopback proxy."""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from config import ConfigError, load_config
from litellm_memory import LiteLLMMemoryBackend
from memory_queue import MAX_BYTES, MAX_ENTRIES, MemoryQueue, QueuedWriteError
from test_litellm_memory import KEY, KEY_ENV, make_backend  # noqa: F401


@pytest.fixture
def operations(make_backend, tmp_path, monkeypatch):
    proxy, _ = make_backend
    persona = tmp_path / "personas" / "default"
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

    return proxy, persona, run


def test_queue_persists_across_processes_and_replays_exact_events_in_order(operations, tmp_path):
    proxy, _, run = operations
    assert run("memory", "add", "Existing rule").returncode == 0
    proxy.replies.append(("GET", "/key/info", 503, False))
    result = run("memory", "add", "Queued create")
    assert result.returncode == 1
    assert "memory write queued" in result.stderr

    queue = MemoryQueue(tmp_path, "default")
    backend = LiteLLMMemoryBackend(load_config(tmp_path), "default", "work", queue=queue)
    try:
        proxy.replies.append(("POST", "/v1/memory", 429, True))
        with pytest.raises(QueuedWriteError):
            backend.reinforce("existing-rule", "2026-01-01")
        proxy.replies.append(("POST", "/v1/memory", 503, False))
        with pytest.raises(QueuedWriteError):
            backend.set_pinned("existing-rule", True)
    finally:
        backend.close()

    status = json.loads(run("queue", "status").stdout)
    assert status["pending"] == 3
    journal = queue.path
    lines = [json.loads(line) for line in journal.read_bytes().splitlines()]
    entries = [line for line in lines if "write" in line]
    assert KEY.encode() not in journal.read_bytes()
    if os.name != "nt":
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    proxy.calls.clear()
    flush = run("queue", "flush")
    assert flush.returncode == 0, flush.stderr
    report = json.loads(flush.stdout)
    assert report["pending"] == 0
    assert [item["id"] for item in report["results"]] == [item["id"] for item in entries]
    posts = [body for method, _, _, body in proxy.calls if method == "POST"]
    assert [body["value"] for body in posts] == ["Queued create", ""]
    assert posts[-1]["metadata"]["record"] == entries[-1]["write"]["data"]
    assert json.loads(run("queue", "flush").stdout)["results"] == []
    assert len(proxy.rows) == 4


@pytest.mark.parametrize("status", [401, 403, 409, 422])
def test_no_queue_when_initial_post_fails_permanently(operations, status):
    proxy, _, run = operations
    proxy.replies.append(("POST", "/v1/memory", status, False))
    assert run("memory", "add", "Invalid scope").returncode == 1
    assert json.loads(run("queue", "status").stdout)["pending"] == 0
    proxy.calls.clear()
    assert run("queue", "flush").returncode == 0
    assert proxy.calls == []


@pytest.mark.parametrize("status", [401, 403, 409, 422])
def test_flush_does_not_repeat_permanent_rejection(operations, status):
    proxy, _, run = operations
    proxy.replies.append(("POST", "/v1/memory", 503, False))
    assert run("memory", "add", "A deferred rule").returncode == 1
    proxy.replies.append(("POST", "/v1/memory", status, False))
    flush = run("queue", "flush")
    assert flush.returncode == 1
    report = json.loads(flush.stdout)
    assert report["pending"] == 0
    assert report["totals"]["conflict" if status == 409 else "rejected"] == 1
    proxy.calls.clear()
    assert run("queue", "flush").returncode == 0
    assert proxy.calls == []


def test_queue_never_redirects_scope_or_overwrites_newer_causal_heads(operations, tmp_path):
    proxy, _, run = operations
    assert run("memory", "add", "Existing rule").returncode == 0
    config = load_config(tmp_path)
    backend = LiteLLMMemoryBackend(config, "default", "work", queue=MemoryQueue(tmp_path, "default"))
    try:
        proxy.replies.append(("POST", "/v1/memory", 503, False))
        with pytest.raises(QueuedWriteError):
            backend.set_status("existing-rule", "evicted", "2026-11-20")
        backend.set_status("existing-rule", "evicted", "2026-11-21")
    finally:
        backend.close()
    proxy.user = "different-user"
    proxy.calls.clear()
    report = json.loads(run("queue", "flush").stdout)
    assert report["pending"] == 1 and report["results"][0]["outcome"] == "blocked"
    assert [method for method, *_ in proxy.calls] == ["GET"]
    proxy.user = "server-user"
    proxy.calls.clear()
    report = json.loads(run("queue", "flush").stdout)
    assert report["pending"] == 0 and report["totals"]["conflict"] == 1
    assert all(method == "GET" for method, *_ in proxy.calls)
    assert len(proxy.rows) == 2


def test_parallel_sync_guard_and_explicit_local_mode(operations, monkeypatch):
    proxy, persona, run = operations
    monkeypatch.setenv("AUTOLEARN_SYNC_API_KEY", "fake-legacy-value")
    for command in [
        ("sync", "push"), ("sync", "pull"), ("memory", "add", "No parallel write"),
        ("memory", "compose"), ("queue", "flush"),
    ]:
        result = run(*command)
        assert result.returncode == 1
        assert "legacy sync" in result.stderr
        assert "fake-legacy-value" not in result.stderr
    assert not proxy.calls and not persona.exists()
    status = json.loads(run("memory", "status").stdout)
    assert status["backend"] == "litellm" and status["legacy_sync_configured"] and status["legacy_sync_blocked"]
    result = run("memory", "compose", "--backend-only")
    assert result.stdout.strip() == "litellm"

    monkeypatch.setenv("AUTOLEARN_MEMORY_BACKEND", "local")
    result = run("sync", "push")
    assert "Not logged in" in result.stderr
    assert "authoritative" not in result.stderr
    assert run("memory", "add", "Local learning works").returncode == 0
    assert not proxy.calls


def test_flush_stops_on_temporary_failure_and_resumes_later(operations):
    proxy, _, run = operations
    assert run("memory", "add", "Base rule").returncode == 0
    proxy.replies.append(("POST", "/v1/memory", 503, False))
    assert run("memory", "add", "First queued").returncode == 1
    proxy.replies.append(("POST", "/v1/memory", 503, False))
    assert run("memory", "add", "Second queued").returncode == 1
    assert json.loads(run("queue", "status").stdout)["pending"] == 2
    proxy.replies.append(("POST", "/v1/memory", 429, True))
    proxy.calls.clear()
    flush = run("queue", "flush")
    assert flush.returncode == 1
    report = json.loads(flush.stdout)
    assert report["results"][0]["outcome"] == "retry-later"
    assert report["pending"] == 2
    assert [body["value"] for method, _, _, body in proxy.calls if method == "POST"] == ["First queued"]
    proxy.calls.clear()
    assert run("queue", "flush").returncode == 0
    report = json.loads(run("queue", "flush").stdout)
    assert report["results"] == [] and report["totals"]["applied"] == 2


def test_expired_entries_are_acknowledged_without_replay(operations, tmp_path):
    proxy, _, run = operations
    assert run("memory", "add", "Base rule").returncode == 0
    proxy.replies.append(("POST", "/v1/memory", 503, False))
    assert run("memory", "add", "Stale queued").returncode == 1
    journal = tmp_path / ".memory-queue" / "default" / "writes.jsonl"
    stale = int(time.time()) - 8 * 24 * 60 * 60
    repaired = []
    for line in journal.read_bytes().splitlines(keepends=True):
        entry = json.loads(line)
        if "write" in entry:
            entry["at"] = stale
            line = json.dumps(entry).encode("ascii") + b"\n"
        repaired.append(line)
    journal.write_bytes(b"".join(repaired))
    status = json.loads(run("queue", "status").stdout)
    assert status["expired"] == 1 and status["oldest_age_seconds"] >= 8 * 24 * 60 * 60
    proxy.calls.clear()
    flush = run("queue", "flush")
    assert flush.returncode == 1
    report = json.loads(flush.stdout)
    assert report["results"][0]["outcome"] == "expired"
    assert report["pending"] == 0 and report["totals"]["expired"] == 1
    assert proxy.calls == []


def test_queue_limits_fail_visibly_and_keep_pending_entries(tmp_path):
    queue = MemoryQueue(tmp_path, "default")
    for index in range(MAX_ENTRIES):
        queue.enqueue({"project": "work", "data": {"id": f"rule-{index}", "text": "queued"}})
    assert queue.status()["pending"] == MAX_ENTRIES
    with pytest.raises(ConfigError, match="entry limit"):
        queue.enqueue({"project": "work", "data": {"id": "overflow", "text": "queued"}})
    assert queue.status()["pending"] == MAX_ENTRIES

    other = MemoryQueue(tmp_path, "wide")
    with pytest.raises(ConfigError, match="journal is full"):
        other.enqueue({"project": "work", "data": {"id": "big", "text": "x" * MAX_BYTES}})
    assert other.status()["pending"] == 0


def test_interrupted_append_is_repaired_without_dropping_entries(tmp_path):
    queue = MemoryQueue(tmp_path, "default")
    queue.enqueue({"project": "work", "data": {"id": "one", "text": "queued"}})
    with queue.path.open("ab") as journal:
        journal.write(b'{"id": "tor')
    status = queue.status()
    assert status["interrupted_append"] is True and status["pending"] == 1
    queue.enqueue({"project": "work", "data": {"id": "two", "text": "queued"}})
    status = queue.status()
    assert status["interrupted_append"] is False and status["pending"] == 2
