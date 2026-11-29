import copy
import json
import logging
import os
import stat
import threading
import time
import unittest
from collections import deque
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import load_config
from litellm_decisions import (
    DecisionRequestError,
    DecisionResponseError,
    DecisionsBudgetExhausted,
    DecisionsDisabled,
    DecisionsError,
    DecisionsNotConfigured,
    LiteLLMDecisions,
)
from litellm_transport import ErrorKind, LiteLLMError

STORAGE_KEY_NAME = "AUTOLEARN_LITELLM_STORAGE_KEY"
STORAGE_KEY = "synthetic-storage-credential"
MODEL_KEY_NAME = "AUTOLEARN_LITELLM_MODEL_KEY"
MODEL_KEY = "synthetic-model-credential"
INFERENCE_KEY_NAME = "AUTOLEARN_INFERENCE_KEY"
INFERENCE_KEY = "synthetic-inference-credential"
MODEL_ALIAS = "synthetic-decision-alias"
INPUT_TEXT = "Synthetic learning signal that must never appear in logs."


def reply(status=200, data=None):
    payload = json.dumps({} if data is None else data).encode()
    return status, {"Content-Length": str(len(payload))}, payload


def usage():
    return {
        "input_tokens": 20,
        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
        "output_tokens": 4,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 24,
    }


def questions():
    return [
        {
            "type": "choice",
            "name": "route",
            "instructions": "Choose a route.",
            "choices": [
                {"value": "memory", "description": "Keep a note."},
                {"value": "skill", "description": "Make a procedure."},
            ],
        },
        {
            "type": "score",
            "name": "evidence",
            "instructions": "Rate the evidence.",
            "levels": [
                {"label": "weak"},
                {"label": "moderate"},
                {"label": "strong"},
            ],
        },
    ]


def valid_response():
    return {
        "model": MODEL_ALIAS,
        "answers": [
            {
                "type": "choice",
                "name": "route",
                "choice": "memory",
                "probabilities": [
                    {"value": "memory", "probability": 0.8},
                    {"value": "skill", "probability": 0.2},
                ],
                "confidence": 0.8,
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


class DecisionsTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.home = TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.env = self.enterContext(patch.dict(os.environ, {
            STORAGE_KEY_NAME: STORAGE_KEY,
            MODEL_KEY_NAME: MODEL_KEY,
            INFERENCE_KEY_NAME: INFERENCE_KEY,
        }))
        self.config = self.load({
            "AUTOLEARN_LITELLM_BASE_URL": self.origin,
            "AUTOLEARN_LITELLM_STORAGE_KEY_REF": f"env:{STORAGE_KEY_NAME}",
            "AUTOLEARN_LITELLM_MODEL_KEY_REF": f"env:{MODEL_KEY_NAME}",
            "AUTOLEARN_LITELLM_MAX_RETRIES": "0",
            "AUTOLEARN_LITELLM_READ_TIMEOUT_SECONDS": "0.2",
            "AUTOLEARN_DECISIONS_ENABLED": "true",
            "AUTOLEARN_DECISIONS_MODEL": MODEL_ALIAS,
            "AUTOLEARN_DECISIONS_MAX_CALLS_PER_RUN": "10",
            "AUTOLEARN_DECISIONS_MAX_CALLS_PER_DAY": "100",
        })
        self.budget = Path(self.home.name) / "decisions-budget.json"
        self.delays = []
        self.clock = [1_800_000_000.0]

    def load(self, overrides):
        return load_config(Path(self.home.name), environ=overrides)

    def make_client(self, config=None, **kwargs):
        client = LiteLLMDecisions(
            self.config if config is None else config,
            budget_path=self.budget,
            sleep=self.delays.append,
            clock=lambda: self.clock[0],
            **kwargs,
        )
        self.addCleanup(client.close)
        return client

    def decision_config(self, **changes):
        decisions = replace(self.config.decisions, **changes)
        return replace(self.config, decisions=decisions)

    def proxy_config(self, config=None, **changes):
        base = self.config if config is None else config
        return replace(base, litellm=replace(base.litellm, **changes))

    def request_body(self, index=0):
        return json.loads(self.server.requests[index][3])

    def test_disabled_makes_no_request(self):
        config = self.decision_config(enabled=False)
        with self.assertRaisesRegex(DecisionsDisabled, "disabled"):
            self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(self.server.requests, [])
        self.assertFalse(self.budget.exists())

    def test_not_configured_is_explicit_and_makes_no_request(self):
        config = self.decision_config(model=None)
        with self.assertRaisesRegex(DecisionsNotConfigured, "decisions.model"):
            self.make_client(config).decide(INPUT_TEXT, questions())
        config = self.decision_config()
        config = self.proxy_config(config, model_key_ref=None)
        with self.assertRaisesRegex(DecisionsNotConfigured, "model_key_ref"):
            self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(self.server.requests, [])

    def test_choice_score_answers_and_inference_auth(self):
        self.server.responses.append(reply(200, valid_response()))
        result = self.make_client().decide(INPUT_TEXT, questions())
        self.assertEqual(result["model"], MODEL_ALIAS)
        self.assertEqual(result["answers"][0]["choice"], "memory")
        self.assertEqual(result["answers"][1]["score"], 1)
        self.assertEqual(result["usage"]["total_tokens"], 24)
        command, path, headers, _ = self.server.requests[0]
        self.assertEqual((command, path), ("POST", "/v1/decisions"))
        self.assertEqual(headers.get("Authorization"), f"Bearer {MODEL_KEY}")
        self.assertNotIn(STORAGE_KEY, headers.get("Authorization", ""))
        body = self.request_body()
        self.assertEqual(body["model"], MODEL_ALIAS)
        self.assertEqual([item["name"] for item in body["questions"]], ["route", "evidence"])
        self.assertEqual(body["questions"][0]["choices"][1]["value"], "skill")
        self.assertEqual(stat.S_IMODE(self.budget.stat().st_mode), 0o600)

    def test_decisions_base_url_can_override_the_proxy_origin(self):
        config = replace(
            self.proxy_config(base_url="http://127.0.0.1:1"),
            decisions=replace(self.config.decisions, base_url=self.origin),
        )
        self.server.responses.append(reply(200, valid_response()))
        self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(self.server.requests[0][1], "/v1/decisions")

    def test_separate_inference_key_reference_is_used(self):
        config = self.load({
            "AUTOLEARN_LITELLM_BASE_URL": self.origin,
            "AUTOLEARN_LITELLM_MODEL_KEY_REF": f"env:{MODEL_KEY_NAME}",
            "AUTOLEARN_DECISIONS_ENABLED": "true",
            "AUTOLEARN_DECISIONS_MODEL": MODEL_ALIAS,
            "AUTOLEARN_DECISIONS_KEY_REF": f"env:{INFERENCE_KEY_NAME}",
        })
        self.server.responses.append(reply(200, valid_response()))
        self.make_client(config).decide(INPUT_TEXT, questions())
        headers = self.server.requests[0][2]
        self.assertEqual(headers.get("Authorization"), f"Bearer {INFERENCE_KEY}")

    def test_predicate_and_refusal_are_typed(self):
        predicate_questions = [{
            "type": "predicate",
            "name": "recurring",
            "instructions": "Is this recurring?",
        }]
        self.server.responses.append(reply(200, {
            "model": MODEL_ALIAS,
            "answers": [{"type": "predicate", "name": "recurring", "probability": 0.75}],
            "usage": usage(),
        }))
        result = self.make_client().decide(INPUT_TEXT, predicate_questions)
        self.assertEqual(result["answers"][0], {
            "type": "predicate", "name": "recurring", "probability": 0.75,
        })
        self.server.responses.append(reply(200, {
            "model": MODEL_ALIAS,
            "answers": [{"type": "refusal", "name": "recurring"}],
            "usage": usage(),
        }))
        result = self.make_client().decide(INPUT_TEXT, predicate_questions)
        self.assertEqual(result["answers"][0], {"type": "refusal", "name": "recurring"})

    def test_invalid_response_is_an_error(self):
        mutations = [
            lambda data: data["answers"].pop(),
            lambda data: data["answers"][0].update({"type": "predicate"}),
            lambda data: data["answers"][0].update({"choice": "other"}),
            lambda data: data["answers"][0]["probabilities"][0].update({"label": "memory"}),
            lambda data: data["answers"][1].update({"score": 9}),
            lambda data: data["answers"][1]["probabilities"][0].update({"label": "wrong"}),
            lambda data: data["answers"][0].update({"confidence": 2}),
            lambda data: data.pop("usage"),
            lambda data: data["usage"].update({"total_tokens": -1}),
        ]
        for mutate in mutations:
            data = copy.deepcopy(valid_response())
            mutate(data)
            self.server.responses.append(reply(200, data))
            with self.assertRaises(DecisionResponseError):
                self.make_client().decide(INPUT_TEXT, questions())

    def test_request_limits_reject_before_the_call(self):
        cases = [
            lambda: self.make_client(self.decision_config(max_questions=1)).decide(
                INPUT_TEXT, questions()),
            lambda: self.make_client().decide(INPUT_TEXT, [{
                "type": "box", "name": "box", "instructions": "Draw it.",
            }]),
            lambda: self.make_client().decide(INPUT_TEXT, [{
                "type": "choice", "name": "one", "instructions": "Pick.",
                "choices": [{"value": "a"}],
            }]),
            lambda: self.make_client().decide(INPUT_TEXT, [{
                "type": "score", "name": "one", "instructions": "Rate.",
                "levels": [{"label": "only"}],
            }]),
            lambda: self.make_client().decide(INPUT_TEXT, [{
                "type": "choice", "name": "dupe", "instructions": "Pick.",
                "choices": [{"value": True}, {"value": "true"}],
            }]),
            lambda: self.make_client(self.decision_config(
                context_budget_tokens=200, question_budget_tokens=180,
            )).decide("x" * 500, questions()),
        ]
        for case in cases:
            with self.assertRaises(DecisionRequestError):
                case()
        self.assertEqual(self.server.requests, [])

    def test_systemone_round_trip(self):
        self.server.responses.append(reply(200, {
            "model": MODEL_ALIAS,
            "answers": {
                "recurring": {"type": "noul", "noul": 0.9},
                "route": {
                    "type": "choice", "choice": "memory",
                    "probabilities": {"memory": 0.8, "skill": 0.2},
                    "confidence": 0.8,
                },
                "evidence": {
                    "type": "score", "score": 1,
                    "legend": {"weak": "Little evidence."},
                    "probabilities": {"weak": 0.2, "moderate": 0.7, "strong": 0.1},
                    "confidence": 0.7,
                },
            },
            "usage": usage(),
        }))
        result = self.make_client().systemone({"signal": "synthetic"}, {
            "recurring": {"type": "noul", "instructions": "Is it recurring?"},
            "route": {"type": "choice", "criteria": {"memory": None, "skill": "Procedure."}},
            "evidence": {"type": "score", "criteria": ["weak", "moderate", "strong"]},
        })
        self.assertEqual(result["answers"]["route"]["choice"], "memory")
        self.assertEqual(self.server.requests[0][1], "/v1/systemone")
        body = self.request_body()
        self.assertEqual(body["state"], {"signal": "synthetic"})
        self.assertEqual(list(body["questions"]), ["recurring", "route", "evidence"])

    def test_systemone_invalid_answer_is_an_error(self):
        self.server.responses.append(reply(200, {
            "answers": {
                "route": {
                    "type": "choice", "choice": "other",
                    "probabilities": {"memory": 1.0},
                },
            },
        }))
        with self.assertRaises(DecisionResponseError):
            self.make_client().systemone({}, {
                "route": {"type": "choice", "criteria": {"memory": None, "skill": None}},
            })

    def test_retry_429_then_success(self):
        config = self.proxy_config(max_retries=1)
        self.server.responses.extend((
            reply(429, {"error": {"message": "rate limited"}}),
            reply(200, valid_response()),
        ))
        result = self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(result["answers"][0]["choice"], "memory")
        self.assertEqual(len(self.server.requests), 2)
        self.assertEqual(self.delays, [0.5])

    def test_5xx_exhaustion_is_a_transport_error(self):
        config = self.proxy_config(max_retries=1)
        self.server.responses.extend((
            reply(503, {"error": {"message": "unavailable"}}),
            reply(503, {"error": {"message": "unavailable"}}),
        ))
        with self.assertRaises(LiteLLMError) as caught:
            self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(len(self.server.requests), 2)

    def test_timeout_is_a_transport_error(self):
        config = self.proxy_config(max_retries=0)
        config = replace(config, decisions=replace(config.decisions, timeout_seconds=0.1))
        self.server.responses.append(lambda _handler: (time.sleep(0.3), reply(200, valid_response()))[1])
        with self.assertRaises(LiteLLMError) as caught:
            self.make_client(config).decide(INPUT_TEXT, questions())
        self.assertEqual(caught.exception.kind, ErrorKind.TIMEOUT)

    def test_daily_and_per_run_budgets(self):
        self.server.responses.extend((reply(200, valid_response()), reply(200, valid_response())))
        config = self.decision_config(max_calls_per_run=1, max_calls_per_day=1)
        client = self.make_client(config)
        client.decide(INPUT_TEXT, questions())
        with self.assertRaisesRegex(DecisionsBudgetExhausted, "per-run"):
            client.decide(INPUT_TEXT, questions())

    def test_shared_run_key_caps_calls_across_clients(self):
        config = self.decision_config(max_calls_per_run=1, max_calls_per_day=10)
        self.server.responses.append(reply(200, valid_response()))
        key = ("shared-run", id(self))
        self.make_client(config, run_key=key).decide(INPUT_TEXT, questions())
        with self.assertRaisesRegex(DecisionsBudgetExhausted, "per-run"):
            self.make_client(config, run_key=key).decide(INPUT_TEXT, questions())

    def test_daily_budget_rolls_over_with_the_utc_date(self):
        self.server.responses.extend((reply(200, valid_response()) for _ in range(2)))
        config = self.decision_config(max_calls_per_run=5, max_calls_per_day=1)
        client = self.make_client(config)
        client.decide(INPUT_TEXT, questions())
        with self.assertRaisesRegex(DecisionsBudgetExhausted, "per-day"):
            client.decide(INPUT_TEXT, questions())
        self.clock[0] += 86_400
        client.decide(INPUT_TEXT, questions())

    def test_corrupt_budget_state_fails_closed(self):
        self.budget.write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(DecisionsError, "budget state is unreadable"):
            self.make_client().decide(INPUT_TEXT, questions())
        self.assertEqual(self.server.requests, [])

    def test_logs_exclude_input_answers_and_credentials(self):
        self.server.responses.append(reply(200, valid_response()))
        with self.assertLogs(level="DEBUG") as captured:
            self.make_client().decide(INPUT_TEXT, questions())
        rendered = "\n".join(captured.output)
        self.assertNotIn(INPUT_TEXT, rendered)
        self.assertNotIn(MODEL_KEY, rendered)
        self.assertNotIn(STORAGE_KEY, rendered)
        self.assertNotIn("memory", rendered.lower())

    def test_review_need_is_advisory_only(self):
        self.server.responses.append(reply(200, {
            "model": MODEL_ALIAS,
            "answers": [
                {
                    "type": "choice", "name": "review_need", "choice": "review",
                    "probabilities": [{"value": "review", "probability": 0.9}],
                },
                {
                    "type": "score", "name": "benefit", "score": 2,
                    "probabilities": [
                        {"value": 0, "label": "low", "probability": 0.1},
                        {"value": 1, "label": "medium", "probability": 0.2},
                        {"value": 2, "label": "high", "probability": 0.7},
                    ],
                },
            ],
            "usage": usage(),
        }))
        result = self.make_client().review_need(pending_reviews=3, observations=12)
        self.assertEqual(result["answers"][0]["choice"], "review")
        body = self.request_body()
        self.assertIn("Pending reviews: 3", body["input"])
