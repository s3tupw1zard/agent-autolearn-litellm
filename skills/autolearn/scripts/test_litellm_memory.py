import json
import os
import re
import subprocess
import sys
import threading
from collections import deque
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from config import ConfigError, load_config
from litellm_memory import ConflictError, RecordError
from litellm_transport import ErrorKind, LiteLLMError
import retention
from registry import new_record
from storage import open_memory_backend


KEY_ENV = "AUTOLEARN_LITELLM_STORAGE_KEY_TEST"
KEY = "fake-litellm-storage-key"
PRIVATE = "private synthetic memory /outside/personal"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        target = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        headers = {}
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            status, response = 401, {}
        else:
            method, path = self.command, target.path
            query = parse_qs(target.query)
            body = json.loads(body) if body else None
            self.server.calls.append((method, path, query, body))
            pending = self.server.replies
            if pending and pending[0][:2] == (method, path):
                _, _, status, commit = pending.popleft()
                if commit:
                    assert self.server.dispatch(method, path, query, body)[0] == 200
                response = {"error": {"message": PRIVATE, "code": "synthetic_private_code", "type": KEY}}
                if status == 429:
                    headers["Retry-After"] = "0"
            else:
                status, response = self.server.dispatch(method, path, query, body)
        payload = json.dumps(response).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = do_PUT = handle_request


class Proxy(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.user = "server-user"
        self.team = None
        self.rows = {}
        self.calls = []
        self.sequence = 0
        self.replies = deque()
        self.list_override = None
        self.get_override = {}

    def visible(self, row):
        return (self.user is not None and self.user == row["user_id"]
                or self.team is not None and self.team == row["team_id"])

    def dispatch(self, method, path, query, body):
        if method == "GET" and path == "/key/info" and not query:
            return 200, {"info": {"user_id": self.user, "team_id": self.team}}
        if method == "POST" and path == "/v1/memory":
            if any(body[name] not in (None, expected)
                   for name, expected in (("user_id", self.user), ("team_id", self.team))):
                return 403, {}
            if self.user is None and self.team is None:
                return 400, {}
            key = body["key"]
            if key in self.rows:
                return 409, {}
            self.sequence += 1
            self.rows[key] = row = dict(body, memory_id=f"row-{self.sequence}",
                                        user_id=self.user, team_id=self.team)
            return 200, row
        if method == "GET" and path == "/v1/memory":
            if self.list_override is not None:
                return 200, {"memories": self.list_override(query), "total": 0}
            rows = [row for key, row in reversed(self.rows.items())
                    if key.startswith(query["key_prefix"][0]) and self.visible(row)]
            size, page = int(query["page_size"][0]), int(query["page"][0])
            return 200, {"memories": rows[(page - 1) * size : page * size], "total": len(rows)}
        prefix = "/v1/memory/"
        if not path.startswith(prefix):
            return 404, {}
        key = path.removeprefix(prefix)
        row = self.rows.get(key)
        if method == "GET" and key in self.get_override:
            return 200, self.get_override[key]
        if row is None or not self.visible(row):
            return 404, {}
        if method == "GET":
            return 200, row
        if row["user_id"] != self.user:
            return 403, {}
        if method == "DELETE":
            del self.rows[key]
            return 200, {"key": key, "deleted": True}
        return 405, {}


@pytest.fixture
def make_backend(tmp_path, monkeypatch):
    proxy = Proxy()
    thread = threading.Thread(target=proxy.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{proxy.server_port}"
    monkeypatch.setenv(KEY_ENV, KEY)
    backends = []

    def make(*, scope="user", persona="default", project="global", **overrides):
        config = load_config(tmp_path, environ={
            "AUTOLEARN_MEMORY_BACKEND": "litellm",
            "AUTOLEARN_MEMORY_SCOPE": scope,
            "AUTOLEARN_LITELLM_BASE_URL": origin,
            "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
            "AUTOLEARN_LITELLM_BACKOFF_INITIAL_SECONDS": "0",
            **overrides,
        })
        backend = open_memory_backend(config, tmp_path / persona, project=project)
        backends.append(backend)
        return backend

    try:
        yield proxy, make
    finally:
        for backend in backends:
            backend.close()
        proxy.shutdown()
        proxy.server_close()
        thread.join(2)


def test_roundtrip_keys_and_diff_save(make_backend, tmp_path):
    proxy, make = make_backend
    backend = make(persona="défaut", project="日本語")
    record = new_record("A synthetic rule: ü", "user", pinned=True, topics=["ü"],
                        created_at="2025-01-01", reinforcements=["2025-02-01"])
    record.update(id="/home/sample/raw/記憶", status="evicted", evicted_at="2025-03-01",
                  updated_at="2025-03-01", reinforced_at="2025-02-01", reinforced_count=1,
                  persona="défaut", project="日本語", retention={"confidence": 0.8},
                  provenance={"source": "review"}, future={"nested": [None, True, {"x": "é"}]})
    backend.save([record])
    key, = proxy.rows
    assert len(key.encode()) <= 200
    assert re.fullmatch(r"v1/(?:[a-f0-9]{32}/){3}mem/[a-f0-9]{32}", key)
    assert proxy.rows[key]["metadata"] == {"schema_version": 1, "record": record}
    assert proxy.rows[key]["value"] == record["text"]
    assert not (tmp_path / "défaut").exists()
    independent = make(persona="défaut", project="日本語")
    assert independent.load() == [record]
    assert independent.get(record["id"]) == record
    assert independent.load_active() == []

    backend.save([record])
    other = backend.add("Another synthetic rule")
    backend.save([{"id": record["id"], "pinned": False, "retention_score": 0.3}])
    backend.save([])
    assert independent.get(record["id"]) == dict(record, pinned=False, retention_score=0.3)
    assert independent.load_active() == [other]
    assert proxy.rows[key]["metadata"]["record"] == record
    with pytest.raises(ConflictError):
        backend.update({"id": record["id"], "text": "changed content"})
    with pytest.raises(ConflictError):
        backend.update({"id": record["id"], "future": {}})
    assert [method for method, *_ in proxy.calls if method not in ("GET", "POST")] == []


def test_retention_scoring_and_eviction_write_remote_events(make_backend):
    proxy, make = make_backend
    backend = make()
    fresh = new_record("Fresh synthetic rule", "memory", created_at="2026-06-01")
    stale = new_record("Stale synthetic rule", "user", created_at="2020-01-01")
    backend.save([fresh, stale])
    proxy.calls.clear()

    summary = retention.score_all(backend, now="2026-06-02")
    assert summary == {"total": 2, "hot": 1, "warm": 0, "cold": 0, "evictable": 1}
    scored = {record["id"]: record for record in make().load()}
    assert scored[fresh["id"]]["tier"] == "hot"
    assert scored[stale["id"]]["tier"] == "evictable"
    assert scored[fresh["id"]]["retention_score"] > scored[stale["id"]]["retention_score"]
    assert scored[fresh["id"]]["scored_at"] == "2026-06-02"
    assert {method for method, *_ in proxy.calls} <= {"GET", "POST"}
    assert not [path for method, path, *_ in proxy.calls if method in ("PUT", "PATCH")]

    dry_run = retention.evict(backend, now="2026-06-02", dry_run=True)
    assert dry_run["evicted"] == 0
    assert [candidate["id"] for candidate in dry_run["candidates"]] == [stale["id"]]
    assert make().load_active() == [scored[fresh["id"]], scored[stale["id"]]]

    result = retention.evict(backend, now="2026-06-02")
    assert result["evicted"] == 1
    independent = make()
    assert independent.load_active() == [scored[fresh["id"]]]
    evicted = independent.get(stale["id"])
    assert (evicted["status"], evicted["evicted_at"]) == ("evicted", "2026-06-02")
    assert evicted["text"] == stale["text"]
    base = next(row for key, row in proxy.rows.items() if "/evt/" not in key)
    assert base["metadata"]["record"]["status"] == "active"

def test_paginated_scope_filtering_and_deduplication(make_backend):
    proxy, make = make_backend
    backend = make(project="alpha")
    records = [backend.add(f"Synthetic record {index}") for index in range(18)]
    base = next(iter(proxy.rows.values()))
    sibling = make(project="beta").add(records[0]["text"])
    make(persona="other", project="alpha").add(records[0]["text"])
    assert sibling == records[0]
    proxy.calls.clear()
    assert {r["id"] for r in backend.load()} == {r["id"] for r in records}
    lists = [query for method, path, query, _ in proxy.calls if path == "/v1/memory"]
    assert [query["page"] for query in lists] == [["1"], ["2"], ["3"]]
    assert all(query["key_prefix"][0] == base["key"].rsplit("/", 1)[0] + "/" for query in lists)

    foreign_rows = list(proxy.rows.values())[-2:]
    poison_project = deepcopy(base)
    poison_project["metadata"]["record"]["project"] = "beta"
    poison_identity = dict(base, user_id="another-user")
    poison_same_user_team = dict(base, team_id="unrelated-team")
    proxy.list_override = lambda query: (
        [base, *foreign_rows, poison_project, poison_identity, poison_same_user_team]
        if query["page"] == ["1"] else [base] if query["page"] == ["2"] else []
    )
    assert backend.load() == [records[0]]
    for row in (poison_identity, poison_same_user_team, poison_project, *foreign_rows):
        proxy.get_override[base["key"]] = row
        assert backend.get(records[0]["id"]) is None


def test_namespaces_follow_identity_mapping(make_backend, tmp_path):
    proxy, make = make_backend
    (tmp_path / "litellm.yaml").write_text(
        "identity: {personas: {default: personal, renamed: personal}, projects: {work: default}}\n"
    )
    work = make(project="work")
    record = work.add("Scoped rule")
    key, = proxy.rows
    with pytest.raises(ConfigError, match="does not map"):
        make(persona="renamed", project="work")
    (tmp_path / "litellm.yaml").write_text(
        "identity: {personas: {renamed: personal}, projects: {work: renamed}}\n"
    )
    assert make(persona="renamed", project="work").get(record["id"]) == record
    assert list(proxy.rows) == [key]


def test_team_reads_same_team_and_only_owner_mutates(make_backend):
    proxy, make = make_backend
    proxy.team = "engineering"
    backend = make(scope="team")
    record = backend.add("A team rule")
    key, = proxy.rows
    assert (proxy.rows[key]["user_id"], proxy.rows[key]["team_id"]) == ("server-user", "engineering")
    proxy.user = "teammate"
    assert backend.load() == [record]
    assert backend.get(record["id"]) == record
    for operation in (lambda: backend.set_pinned(record["id"], True), lambda: backend.remove(record["id"])):
        with pytest.raises(LiteLLMError) as error:
            operation()
        assert error.value.status == 403
    proxy.user = "server-user"
    proxy.team = "different-team"  # upstream OR-visibility alone would include this user's original row
    assert backend.load() == []
    assert backend.get(record["id"]) is None
    with pytest.raises(ConfigError, match="must not be bound to a team"):
        make().load()
    proxy.team = None
    with pytest.raises(ConfigError, match="must be bound to a team"):
        backend.load()
    proxy.user = None
    with pytest.raises(ConfigError, match="user-bound"):
        make().load()


def test_post_conflict_requires_authorized_canonical_readback(make_backend):
    proxy, make = make_backend
    backend = make()
    record = new_record("Retry the same record", "memory", created_at="2026-01-01")
    proxy.replies.append(("POST", "/v1/memory", 503, True))
    backend.save([record])
    posts = [call for call in proxy.calls if call[0] == "POST"]
    assert len(posts) == 2 and posts[0] == posts[1]
    assert backend.get(record["id"]) == record

    key, = proxy.rows
    original = deepcopy(proxy.rows[key])
    different_record = dict(original, value="other",
                            metadata={"schema_version": 1, "record": dict(record, text="other")})
    for replacement in (dict(original, user_id="foreign-user"), different_record, dict(original, metadata=None)):
        proxy.rows[key] = replacement
        proxy.replies.append(("GET", f"/v1/memory/{key}", 404, False))
        with pytest.raises(ConflictError) as error:
            backend.save([record])
        assert error.value.status == 409
        assert proxy.rows[key] == replacement

    proxy.rows[key] = original
    proxy.replies.extend((
        ("GET", f"/v1/memory/{key}", 404, False),
        ("GET", f"/v1/memory/{key}", 403, False),
    ))
    with pytest.raises(LiteLLMError) as error:
        backend.save([record])
    assert error.value.status == 403


def test_reinforcement_replay_stale_fields_and_explicit_remove(make_backend):
    proxy, make = make_backend
    backend = make()
    record = backend.add("Reinforce this")
    id_ = record["id"]
    assert backend.find_by_text("  Reinforce this  ") == record
    assert backend.find_by_text("Reinforce-this") is None
    stale = backend.get(id_)
    backend.set_pinned(id_, True)
    stale["retention_score"] = 0.5
    backend.update(stale)
    stale["retention_score"] = 0.6
    with pytest.raises(ConflictError):
        backend.update(stale)
    backend.set_status(id_, "evicted", "2026-01-02")
    assert backend.load_active() == []
    first = backend.reinforce(id_, "2026-01-03")
    assert first["status"] == "active" and first["evicted_at"] is None
    assert first["pinned"] and first["retention_score"] == 0.5
    assert backend.reinforce(id_, "2026-01-03") == first
    assert len([key for key in proxy.rows if "/evt/" in key]) == 4
    assert backend.reinforce(id_, "2026-01-01")["reinforcements"] == ["2026-01-01", "2026-01-03"]
    latest = backend.get(id_)
    latest["reinforcements"].pop()
    latest["last_reinforced"] = "2026-01-01"
    backend.update(latest)
    assert backend.reinforce(id_, "2026-01-03")["last_reinforced"] == "2026-01-01"
    event = deepcopy(next(row for key, row in proxy.rows.items() if "/evt/" in key))
    assert backend.remove(id_)
    assert proxy.rows == {}
    assert not backend.remove(id_)
    assert backend.get(id_) is None
    assert backend.reinforce(id_) is None
    proxy.rows[event["key"]] = event  # Simulate a late append to the deleted generation.
    assert backend.add(record["text"]) == record
    assert backend.get(id_) == record


def test_concurrent_event_heads_merge_or_conflict(make_backend):
    _, make = make_backend
    backend = make()
    id_ = backend.add("Concurrent field changes")["id"]
    scope = backend._scope()
    # Take the same pre-write snapshot for independent writers. Their writes
    # still use the real wire transport and read-back path through the fake proxy.
    snapshot = backend._state(id_, scope)
    backend._merge(scope, snapshot, {"pinned": True, "retention_score": 0.4})
    backend._merge(scope, snapshot, {"pinned": True, "status": "evicted"})
    merged = backend.get(id_)
    assert (merged["pinned"], merged["status"], merged["retention_score"]) == (True, "evicted", 0.4)
    current = backend._state(id_, scope)
    backend._merge(scope, current, {"pinned": False})  # Causally supersede both heads.
    assert backend.get(id_)["pinned"] is False
    backend._merge(scope, snapshot, {"retention_score": 0.2})
    with pytest.raises(ConflictError):
        backend.get(id_)
    with pytest.raises(ConflictError):
        backend.load()
    assert backend.remove(id_)


@pytest.mark.parametrize("status", [401, 403, 422, 429, 503])
def test_http_errors_remain_distinct_and_redacted(make_backend, status, caplog):
    proxy, make = make_backend
    backend = make(AUTOLEARN_LITELLM_MAX_RETRIES="0")
    proxy.replies.append(("POST", "/v1/memory", status, False))
    with caplog.at_level("DEBUG"), pytest.raises(LiteLLMError) as error:
        backend.add(PRIVATE)
    assert (error.value.status, error.value.kind) == (status, ErrorKind.HTTP)
    assert error.value.error_type is None and error.value.error_code is None
    combined = str(error.value) + caplog.text
    assert not any(text in combined for text in (KEY, PRIVATE, "synthetic_private_code"))


def test_429_retry_bounds_and_no_offline_fallback(make_backend, tmp_path):
    proxy, make = make_backend
    backend = make()
    proxy.replies.append(("GET", "/key/info", 429, False))
    assert backend.load() == []
    assert [call[1] for call in proxy.calls].count("/key/info") == 2

    record = backend.add("One record for repeated pages")
    row, = proxy.rows.values()
    proxy.list_override = lambda query: [row] * 16
    with pytest.raises(LiteLLMError) as error:
        backend.load()
    assert error.value.kind == ErrorKind.PAGINATION_LIMIT
    assert [call[2]["page"] for call in proxy.calls if call[2].get("page")][-1] == ["65"]
    proxy.list_override = None
    assert backend.get(record["id"]) == record
    with pytest.raises(RecordError, match="byte limit"):
        backend.add(PRIVATE * 5_000)

    proxy.shutdown()
    proxy.server_close()
    offline = make(AUTOLEARN_LITELLM_MAX_RETRIES="0", AUTOLEARN_LITELLM_OFFLINE="read_cache",
                   AUTOLEARN_LITELLM_CACHE_TTL_SECONDS="10")
    with pytest.raises(LiteLLMError) as error:
        offline.load()
    assert error.value.kind == ErrorKind.CONNECTION
    assert list(tmp_path.iterdir()) == []


def test_cli_uses_project_scope_without_local_initialization(make_backend, tmp_path):
    proxy, _ = make_backend
    (tmp_path / "memory.md").write_text("- Local only, keep untouched\n")

    def run(*args, project="work"):
        env = dict(os.environ, HOME=str(tmp_path), AUTOLEARN_HOME=str(tmp_path),
                   AGENT_PROJECT_NAME=project, AUTOLEARN_MEMORY_BACKEND="litellm",
                   AUTOLEARN_LITELLM_BASE_URL=f"http://127.0.0.1:{proxy.server_port}",
                   AUTOLEARN_LITELLM_MAX_RETRIES="0",
                   AUTOLEARN_LITELLM_STORAGE_KEY_REF=f"env:{KEY_ENV}")
        return subprocess.run([sys.executable, str(Path(__file__).with_name("autolearn.py")), *args],
                              env=env, capture_output=True, text=True, check=False)

    result = run("memory", "add", "Project rule")
    assert result.returncode == 0, result.stderr
    assert "Project rule" in run("memory", "list").stdout
    assert run("memory", "list", project="other").stdout == "Memory is empty.\n"
    result = run("memory", "compose")
    assert result.returncode == 0, result.stderr
    assert "Project rule" in result.stdout
    result = run("topics", "scan")
    assert result.returncode == 1
    assert "requires the local memory backend" in result.stderr
    assert {path.name for path in tmp_path.iterdir()} == {"memory.md", ".memory-queue"}
    assert not (tmp_path / "personas").exists()
    assert (tmp_path / "memory.md").read_text() == "- Local only, keep untouched\n"

    def compose():
        return run("memory", "compose", "--session", "session-a")

    first = compose()
    assert first.returncode == 0, first.stderr
    proxy.calls.clear()
    assert compose().stdout == first.stdout
    assert proxy.calls == []
    result = run("memory", "add", "Changed project rule")
    assert result.returncode == 0, result.stderr
    proxy.calls.clear()
    assert "Changed project rule" in compose().stdout
    assert len(proxy.calls) == 4

    proxy.replies.append(("POST", "/v1/memory", 503, True))
    assert run("memory", "add", "Ambiguous project write").returncode == 1
    proxy.calls.clear()
    assert "Ambiguous project write" in compose().stdout
    assert len(proxy.calls) == 4
    assert (tmp_path / ".recall").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".recall" / "snapshots.sqlite3").stat().st_mode & 0o777 == 0o600
