"""A14: efficiency budgets, transport deadlines and privacy boundaries.

All servers are local fakes; nothing here talks to a LiteLLM deployment.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import autolearn
import privacy
from config import load_config
from litellm_memory import RecordError
from litellm_skills import LiteLLMSkillsBackend, SkillProtocolError
from litellm_transport import ErrorKind, LiteLLMError, LiteLLMTransport
from storage import open_memory_backend

SCRIPTS = Path(__file__).resolve().parent
KEY_ENV = "AUTOLEARN_LITELLM_STORAGE_KEY_EFF"
KEY = "synthetic-efficiency-credential"
LITELLM_ENV = {
    "AUTOLEARN_MEMORY_BACKEND": "litellm",
    "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{KEY_ENV}",
    "AUTOLEARN_LITELLM_MODEL_KEY_REF": "env:AUTOLEARN_LITELLM_MODEL_KEY_EFF",
}


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------

def test_local_defaults_are_unchanged(tmp_path):
    config = load_config(tmp_path, environ={})
    assert config.litellm.deadline_seconds == 60
    assert config.budgets.review_threshold == 5
    assert config.budgets.max_reviews_per_day == 60
    assert config.budgets.max_reviews_per_day_per_project == 0
    assert config.budgets.max_concurrent_reviews == 0
    assert config.budgets.max_review_tokens == 6000
    assert config.budgets.max_record_tokens == 1500
    assert config.budgets.review_timeout_ms == 1_800_000


def test_litellm_conservative_defaults(tmp_path):
    config = load_config(tmp_path, environ={
        **LITELLM_ENV,
        "AUTOLEARN_LITELLM_BASE_URL": "http://127.0.0.1:9",
    })
    assert config.budgets.review_threshold == 10
    assert config.budgets.max_reviews_per_day == 20
    assert config.budgets.max_reviews_per_day_per_project == 10
    assert config.budgets.max_concurrent_reviews == 1
    assert config.budgets.max_review_tokens == 6000
    assert config.budgets.max_record_tokens == 1500


def test_litellm_budget_overrides_and_bounds(tmp_path):
    config = load_config(tmp_path, environ={
        **LITELLM_ENV,
        "AUTOLEARN_LITELLM_BASE_URL": "http://127.0.0.1:9",
        "AUTOLEARN_BUDGETS_REVIEW_THRESHOLD": "7",
        "AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY": "12",
        "AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY_PER_PROJECT": "4",
        "AUTOLEARN_BUDGETS_MAX_CONCURRENT_REVIEWS": "2",
        "AUTOLEARN_BUDGETS_MAX_REVIEW_TOKENS": "1000",
        "AUTOLEARN_BUDGETS_MAX_RECORD_TOKENS": "250",
    })
    assert config.budgets.review_threshold == 7
    assert config.budgets.max_reviews_per_day == 12
    assert config.budgets.max_reviews_per_day_per_project == 4
    assert config.budgets.max_concurrent_reviews == 2
    assert config.budgets.max_review_tokens == 1000
    assert config.budgets.max_record_tokens == 250


def test_budgets_json_is_the_plugin_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOLEARN_HOME", str(tmp_path))
    monkeypatch.setenv("AUTOLEARN_MEMORY_BACKEND", "litellm")
    monkeypatch.setenv("AUTOLEARN_LITELLM_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AUTOLEARN_LITELLM_STORAGE_KEY_REF", f"env:{KEY_ENV}")
    monkeypatch.setenv("AUTOLEARN_LITELLM_MODEL_KEY_REF", "env:AUTOLEARN_LITELLM_MODEL_KEY_EFF")
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "autolearn.py"), "memory", "compose", "--budgets-json"],
        cwd=SCRIPTS, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["backend"] == "litellm"
    assert payload["budgets"]["review_threshold"] == 10
    assert payload["budgets"]["max_reviews_per_day"] == 20
    assert payload["budgets"]["max_reviews_per_day_per_project"] == 10
    assert payload["budgets"]["max_concurrent_reviews"] == 1
    assert payload["budgets"]["max_record_tokens"] == 1500


# ---------------------------------------------------------------------------
# Shared privacy helpers
# ---------------------------------------------------------------------------

def test_shared_sanitizer_removes_paths_urls_and_secrets():
    text = "see https://example.test/a?b=1 and /home/alice/private plus sk-abcdefgh12345678"
    cleaned = privacy.sanitize(text)
    assert "https://" not in cleaned
    assert "/home/alice" not in cleaned
    assert "sk-abcdefgh12345678" not in cleaned
    assert "[URL]" in cleaned and "[PATH]" in cleaned and "[REDACTED]" in cleaned
    assert privacy.find_secret("token=supersecretvalue123") is not None
    assert privacy.find_secret("ordinary prose") is None


def test_truncate_utf8_never_splits_a_code_point():
    text = "äöü" * 100
    cut = privacy.truncate_utf8(text, 11, notice="")
    assert len(cut.encode("utf-8")) <= 11
    assert cut.encode("utf-8").decode("utf-8") == cut


# ---------------------------------------------------------------------------
# Transport deadlines
# ---------------------------------------------------------------------------

class _SlowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path.startswith("/v1/slow"):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "10000")
            self.end_headers()
            try:
                for _ in range(200):
                    self.wfile.write(b"0123456789")
                    self.wfile.flush()
                    time.sleep(0.05)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        payload = b"{}"
        self.send_response(503)
        self.send_header("Retry-After", "0")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class _SlowServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _SlowHandler)
        self.requests = []


def _server_config(tmp_path, origin, **env):
    return load_config(tmp_path, environ={
        **LITELLM_ENV,
        "AUTOLEARN_LITELLM_BASE_URL": origin,
        "AUTOLEARN_LITELLM_READ_TIMEOUT_SECONDS": "5",
        "AUTOLEARN_LITELLM_CONNECT_TIMEOUT_SECONDS": "5",
        "AUTOLEARN_LITELLM_MAX_RETRIES": "2",
        **env,
    })


def _serve(server):
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    return thread


def test_slow_stream_hits_the_deadline_without_retrying(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)
    server = _SlowServer()
    thread = _serve(server)
    delays = []
    client = LiteLLMTransport(
        _server_config(
            tmp_path, f"http://127.0.0.1:{server.server_port}",
            AUTOLEARN_LITELLM_DEADLINE_SECONDS="1",
        ),
        sleep=delays.append,
    )
    try:
        started = time.monotonic()
        with pytest.raises(LiteLLMError) as error:
            with client.stream("/slow") as chunks:
                for _ in chunks:
                    pass
        elapsed = time.monotonic() - started
        assert error.value.kind is ErrorKind.DEADLINE
        assert elapsed < 3
        assert server.requests == ["/v1/slow"], "a deadline must not fan out into retries"
        assert delays == []
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_deadline_stops_a_retry_that_cannot_finish(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)
    server = _SlowServer()
    thread = _serve(server)
    class Clock:
        def __init__(self):
            self.index = 0

        def __call__(self):
            # Advance until just short of the 1s deadline, so the retry check
            # (now + 0.5s backoff >= deadline) fails deterministically.
            value = min(0.95, self.index * 0.2)
            self.index += 1
            return value

    delays = []
    client = LiteLLMTransport(
        _server_config(
            tmp_path, f"http://127.0.0.1:{server.server_port}",
            AUTOLEARN_LITELLM_DEADLINE_SECONDS="1",
            AUTOLEARN_LITELLM_BACKOFF_INITIAL_SECONDS="0.5",
        ),
        sleep=delays.append,
        monotonic=Clock(),
    )
    try:
        with pytest.raises(LiteLLMError) as error:
            client.request_json("GET", "/retry")
        assert error.value.kind is ErrorKind.DEADLINE
        assert delays == [], "no backoff sleep once the deadline cannot be met"
        assert server.requests == ["/v1/retry"]
    finally:
        client.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


# ---------------------------------------------------------------------------
# Central memory byte ceiling and sanitization
# ---------------------------------------------------------------------------

class _MemoryHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/v1/memory/"):
            self._reply(404, {})
            return
        self._reply(200, {"info": {"user_id": "server-user", "team_id": None}})

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(size))
        self.server.writes.append(body)
        self._reply(200, dict(body, memory_id=f"row-{len(self.server.writes)}"))


class _MemoryServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _MemoryHandler)
        self.writes = []


def _memory_backend(tmp_path, origin, monkeypatch, **env):
    monkeypatch.setenv(KEY_ENV, KEY)
    config = load_config(tmp_path, environ={
        **LITELLM_ENV,
        "AUTOLEARN_LITELLM_BASE_URL": origin,
        "AUTOLEARN_LITELLM_MAX_RETRIES": "0",
        "AUTOLEARN_LITELLM_BACKOFF_INITIAL_SECONDS": "0",
        **env,
    })
    return open_memory_backend(config, tmp_path / "default", project="global")


def test_central_writes_are_sanitized(tmp_path, monkeypatch):
    server = _MemoryServer()
    thread = _serve(server)
    backend = _memory_backend(tmp_path, f"http://127.0.0.1:{server.server_port}", monkeypatch)
    try:
        backend.add(
            "keep this https://example.test/a?b=1 /home/alice/private "
            "sk-abcdefgh12345678"
        )
        body = server.writes[0]
        text = body["value"]
        assert "example.test" not in text and "/home/alice" not in text
        assert "sk-abcdefgh12345678" not in text
        assert "[URL]" in text and "[PATH]" in text and "[REDACTED]" in text
        assert body["metadata"]["record"]["text"] == text
    finally:
        backend.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_record_ceiling_rejects_oversized_text_before_write(tmp_path, monkeypatch):
    server = _MemoryServer()
    thread = _serve(server)
    backend = _memory_backend(
        tmp_path, f"http://127.0.0.1:{server.server_port}", monkeypatch,
        AUTOLEARN_BUDGETS_MAX_RECORD_TOKENS="5",  # 20 bytes
    )
    try:
        with pytest.raises(RecordError, match="byte limit"):
            backend.add("x" * 21)
        assert server.writes == []
    finally:
        backend.close()
        server.shutdown()
        server.server_close()
        thread.join(2)


# ---------------------------------------------------------------------------
# Sync boundary and skills payload
# ---------------------------------------------------------------------------

def test_v2_state_is_local_only_and_never_synced():
    files = autolearn.sync_files()
    assert set(files).isdisjoint(autolearn.LOCAL_ONLY_FILES)
    for name in (".v2-lifecycle.json", ".v2-recall.json", ".review_ledger.jsonl"):
        assert name in autolearn.LOCAL_ONLY_FILES
        assert name not in files


def test_skill_create_rejects_credential_shaped_content(tmp_path):
    config = load_config(tmp_path, environ={
        **LITELLM_ENV,
        "AUTOLEARN_LITELLM_BASE_URL": "http://127.0.0.1:9",
    })
    backend = LiteLLMSkillsBackend(
        config,
        skills_dir=tmp_path / "skills",
        archive_dir=tmp_path / "archive",
        usage_file=tmp_path / "usage.json",
        client=object(),
    )
    with pytest.raises(SkillProtocolError, match="credential"):
        backend.create(
            "safe-skill",
            "---\nname: safe-skill\ndescription: demo\n---\n\n"
            "token=supersecretvalue123\n",
        )
