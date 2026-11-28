import json
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import autolearn
from config import load_config

MODEL_KEY_NAME = "AUTOLEARN_LITELLM_MODEL_KEY"
MODEL_KEY = "synthetic-model-credential"
MODEL_ALIAS = "synthetic-decision-alias"


def reply(status=200, data=None):
    payload = json.dumps({} if data is None else data).encode()
    return status, {"Content-Length": str(len(payload))}, payload


def usage():
    return {
        "input_tokens": 30,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": 5,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 35,
    }


def advisory_response():
    return {
        "model": MODEL_ALIAS,
        "answers": [
            {
                "type": "choice",
                "name": "signal_kind",
                "choice": "preference",
                "probabilities": [{"value": "preference", "probability": 0.9}],
                "confidence": 0.9,
            },
            {
                "type": "choice",
                "name": "route",
                "choice": "skill",
                "probabilities": [{"value": "skill", "probability": 0.7}],
                "confidence": 0.7,
            },
            {
                "type": "score",
                "name": "evidence",
                "score": 1,
                "probabilities": [
                    {"value": 0, "label": "weak", "probability": 0.2},
                    {"value": 1, "label": "moderate", "probability": 0.7},
                    {"value": 2, "label": "strong", "probability": 0.1},
                ],
                "confidence": 0.7,
            },
        ],
        "usage": usage(),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.command, self.path, self.headers, body))
        response = self.server.responses.popleft()
        if callable(response):
            response = response(self)
        status, headers, payload = response
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_POST = handle_request


class Server(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.requests = []
        self.responses = deque()


@pytest.fixture
def server():
    instance = Server()
    thread = threading.Thread(target=instance.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield instance
    instance.shutdown()
    instance.server_close()
    thread.join(2)


@pytest.fixture
def persona(tmp_path, monkeypatch):
    directory = tmp_path / "personas" / "default"
    monkeypatch.setattr(autolearn, "DATA_HOME", tmp_path)
    monkeypatch.setattr(autolearn, "PERSONAS_DIR", tmp_path / "personas")
    monkeypatch.setattr(autolearn, "ACTIVE_PERSONA_DIR", directory)
    monkeypatch.setenv(MODEL_KEY_NAME, MODEL_KEY)
    return directory


def make_config(tmp_path, server, overrides=None):
    env = {
        "AUTOLEARN_LITELLM_BASE_URL": f"http://127.0.0.1:{server.server_port}",
        "AUTOLEARN_LITELLM_MODEL_KEY_REF": f"env:{MODEL_KEY_NAME}",
        "AUTOLEARN_LITELLM_MAX_RETRIES": "0",
        "AUTOLEARN_LITELLM_READ_TIMEOUT_SECONDS": "0.2",
        "AUTOLEARN_DECISIONS_ENABLED": "true",
        "AUTOLEARN_DECISIONS_MODEL": MODEL_ALIAS,
    }
    env.update(overrides or {})
    return load_config(tmp_path, environ=env)


def records(persona):
    path = persona / "learning-decisions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_disabled_records_only_the_deterministic_decision(tmp_path, persona, server):
    config = make_config(tmp_path, server, {"AUTOLEARN_DECISIONS_ENABLED": "false"})
    record = autolearn._record_skill_decision(
        "Prefer tabs.", 2, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert server.requests == []
    assert not (tmp_path / "decisions-budget.json").exists()
    assert records(persona)[0]["decision"] == "memory"


def test_advisory_cannot_change_the_deterministic_gate(tmp_path, persona, server):
    server.responses.append(reply(200, advisory_response()))
    config = make_config(tmp_path, server)
    record = autolearn._record_skill_decision(
        "Prefer tabs in generated code.", 2, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert record["advisory"]["answers"][1]["choice"] == "skill"
    assert not (persona / "skills" / "tabs").exists()
    stored = records(persona)[0]
    assert stored["decision"] == "memory"
    assert stored["advisory"]["answers"][1]["choice"] == "skill"
    body = json.loads(server.requests[0][3])
    assert body["model"] == MODEL_ALIAS
    assert [question["name"] for question in body["questions"]] == [
        "signal_kind", "route", "evidence",
    ]
    assert "Prefer tabs in generated code." in body["input"]
    assert server.requests[0][2].get("Authorization") == f"Bearer {MODEL_KEY}"


def test_local_mode_never_calls_decisions(tmp_path, persona, server):
    config = make_config(tmp_path, server)
    record = autolearn._record_skill_decision(
        "Prefer tabs.", 2, mode="local", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert server.requests == []


@pytest.mark.parametrize("failure", [
    lambda _handler: reply(429, {"error": {"message": "rate limited"}}),
    lambda _handler: reply(503, {"error": {"message": "unavailable"}}),
])
def test_http_failures_fall_back_to_the_deterministic_decision(
    tmp_path, persona, server, failure,
):
    server.responses.append(failure)
    config = make_config(tmp_path, server)
    record = autolearn._record_skill_decision(
        "Prefer tabs.", 2, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert len(server.requests) == 1
    assert records(persona)[0]["decision"] == "memory"


def test_timeout_falls_back_to_the_deterministic_decision(tmp_path, persona, server):
    server.responses.append(
        lambda _handler: (time.sleep(0.3), reply(200, advisory_response()))[1]
    )
    config = make_config(tmp_path, server, {"AUTOLEARN_DECISIONS_TIMEOUT_SECONDS": "0.1"})
    record = autolearn._record_skill_decision(
        "Prefer tabs.", 2, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert records(persona)[0]["decision"] == "memory"


def test_not_configured_falls_back_without_a_request(tmp_path, persona, server):
    from dataclasses import replace

    config = make_config(tmp_path, server)
    config = replace(config, decisions=replace(config.decisions, model=None))
    record = autolearn._record_skill_decision(
        "Prefer tabs.", 2, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert server.requests == []


def test_outside_the_borderline_no_advisory_is_requested(tmp_path, persona, server):
    config = make_config(tmp_path, server)
    record = autolearn._record_skill_decision(
        "One isolated observation.", 1, mode="litellm", skill="tabs", config=config,
    )
    assert record["decision"] == "memory"
    assert "advisory" not in record
    assert server.requests == []
