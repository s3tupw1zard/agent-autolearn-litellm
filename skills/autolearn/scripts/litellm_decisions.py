"""Optional advisory Decisions/System One client for the shared LiteLLM proxy.

Only the two confirmed routes of the pinned LiteLLM v1.111.0 contract are used:
``POST /v1/decisions`` and ``POST /v1/systemone``. The client validates request
and response shapes before and after the call, applies a conservative byte
budget (UTF-8 bytes are an upper bound on tokens), and enforces per-run and
per-day call budgets. It never writes learning state and never authorizes a
skill, memory, publication or recurrence decision.

Calls are opt-in. A disabled or unconfigured client raises a deterministic
error before opening a connection; callers keep their existing deterministic
behavior and must not substitute another provider or model alias.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from config import AutolearnConfig, ConfigError, SecretRef
from litellm_transport import LiteLLMError, LiteLLMTransport

_LOG = logging.getLogger(__name__)

DECISIONS_PATH = "/decisions"
SYSTEMONE_PATH = "/systemone"

MAX_WIRE_QUESTIONS = 128
MAX_WIRE_INPUT_TOKENS = 65_536
MAX_WIRE_QUESTION_TOKENS = 32_768
MAX_CHOICES = 255
MIN_CHOICES = 2
MAX_SCORE_LEVELS = 10
MIN_SCORE_LEVELS = 2
MAX_SYSTEMONE_CHOICE_LABELS = 255
MAX_SYSTEMONE_SCORE_LEVELS = 10
MAX_NAME_BYTES = 128
MAX_LABEL_BYTES = 200
MAX_INSTRUCTIONS_BYTES = 32_768

_RUN_COUNTS: dict[object, int] = {}
_RUN_LOCK = RLock()

_SIGNAL_CHOICES = (
    ("correction", "The user corrected a wrong action or answer."),
    ("preference", "The user stated a durable preference or style."),
    ("workflow", "The user described a repeatable procedure."),
    ("other", "The signal does not fit the other categories."),
)
_MEMORY_SKILL_CHOICES = (
    ("skill", "The evidence supports a reusable procedure."),
    ("memory", "The evidence is better kept as a memory or wiki note."),
    ("unsure", "The evidence is too weak or ambiguous for either route."),
)


class DecisionsError(ValueError):
    """Sanitized optional-decisions failure that never contains request content."""


class DecisionsDisabled(DecisionsError):
    """Decisions are explicitly disabled."""


class DecisionsNotConfigured(DecisionsError):
    """Decisions are enabled but a required alias, origin or credential is missing."""


class DecisionsBudgetExhausted(DecisionsError):
    """The per-run or per-day call budget does not allow another request."""


class DecisionRequestError(DecisionsError):
    """A caller-supplied question, input or state does not match the contract."""


class DecisionResponseError(DecisionsError):
    """The proxy returned a response that does not match the request contract."""


def _fail(message: str):
    raise DecisionRequestError(message)


def _text(value, field: str, *, max_bytes: int = MAX_INSTRUCTIONS_BYTES) -> str:
    if not isinstance(value, str):
        _fail(f"{field}: expected text")
    value = value.strip()
    if not value:
        _fail(f"{field}: expected non-empty text")
    if _utf8_len(value) > max_bytes:
        _fail(f"{field}: exceeds the text budget")
    return value


def _optional_text(value, field: str, *, max_bytes: int = MAX_LABEL_BYTES) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(f"{field}: expected text")
    value = value.strip()
    if not value:
        return None
    if _utf8_len(value) > max_bytes:
        _fail(f"{field}: exceeds the text budget")
    return value


def _name(value, field: str) -> str | None:
    if value is None:
        return None
    return _text(value, field, max_bytes=MAX_NAME_BYTES)


def _number(value, field: str, lower: float, upper: float) -> int | float:
    if type(value) not in (int, float) or not lower <= value <= upper:
        _fail(f"{field}: expected a number between {lower} and {upper}")
    return value


def _probability(value, field: str) -> float:
    return float(_number(value, field, 0, 1))


def _usage_int(value, field: str) -> int:
    if type(value) is not int or value < 0:
        _fail(f"{field}: expected a non-negative integer")
    return value


def _utf8_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _json_size(value) -> int:
    try:
        payload = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        _fail("decisions: value is not valid JSON")
    return len(payload)


def _reject_unknown(mapping: Mapping, allowed: set[str], field: str) -> None:
    if set(mapping) - allowed:
        _fail(f"{field}: unknown field")


def _normalize_choice_value(value, field: str):
    if type(value) is bool:
        return value
    if not isinstance(value, str):
        _fail(f"{field}: expected a string or boolean")
    value = value.strip()
    if not value or _utf8_len(value) > MAX_LABEL_BYTES:
        _fail(f"{field}: expected a bounded non-empty string")
    return value


def _choice_key(value) -> str:
    # The provider maps booleans to the strings "true"/"false" for matching.
    if value is True:
        return "true"
    if value is False:
        return "false"
    return value


def _choice_values(choices, field: str) -> tuple[list[dict], list]:
    if not isinstance(choices, list) or not MIN_CHOICES <= len(choices) <= MAX_CHOICES:
        _fail(f"{field}: expected between {MIN_CHOICES} and {MAX_CHOICES} choices")
    result = []
    seen: set[str] = set()
    for index, choice in enumerate(choices):
        item_field = f"{field}[{index}]"
        if not isinstance(choice, Mapping):
            _fail(f"{item_field}: expected an object")
        _reject_unknown(choice, {"value", "description"}, item_field)
        if "value" not in choice:
            _fail(f"{item_field}.value: missing")
        value = _normalize_choice_value(choice["value"], f"{item_field}.value")
        key = _choice_key(value)
        if key in seen:
            _fail(f"{item_field}.value: duplicate choice value")
        seen.add(key)
        result.append({
            "value": value,
            "description": _optional_text(choice.get("description"), f"{item_field}.description"),
        })
    values = [item["value"] for item in result]
    if len({_choice_key(value) for value in values}) != len(values):
        _fail(f"{field}: choice values collide after provider normalization")
    return result, values


def _score_levels(levels, field: str) -> list[dict]:
    if not isinstance(levels, list) or not MIN_SCORE_LEVELS <= len(levels) <= MAX_SCORE_LEVELS:
        _fail(f"{field}: expected between {MIN_SCORE_LEVELS} and {MAX_SCORE_LEVELS} levels")
    result = []
    seen = set()
    for index, level in enumerate(levels):
        item_field = f"{field}[{index}]"
        if not isinstance(level, Mapping):
            _fail(f"{item_field}: expected an object")
        _reject_unknown(level, {"label", "description"}, item_field)
        label = _text(level.get("label"), f"{item_field}.label", max_bytes=MAX_LABEL_BYTES)
        if label in seen:
            _fail(f"{item_field}.label: duplicate level label")
        seen.add(label)
        result.append({
            "label": label,
            "description": _optional_text(level.get("description"), f"{item_field}.description"),
        })
    return result


def normalize_decisions_question(question, index: int) -> dict:
    """Validate one Decisions question and return the documented wire shape."""
    field = f"questions[{index}]"
    if not isinstance(question, Mapping):
        _fail(f"{field}: expected an object")
    kind = question.get("type")
    if kind == "box":
        _fail(f"{field}: box questions are not supported")
    if kind == "predicate":
        _reject_unknown(question, {"type", "name", "instructions"}, field)
        return {
            "type": "predicate",
            "name": _name(question.get("name"), f"{field}.name"),
            "instructions": _text(question.get("instructions"), f"{field}.instructions"),
        }
    if kind == "choice":
        _reject_unknown(question, {"type", "name", "instructions", "choices"}, field)
        choices, _ = _choice_values(question.get("choices"), f"{field}.choices")
        return {
            "type": "choice",
            "name": _name(question.get("name"), f"{field}.name"),
            "instructions": _text(question.get("instructions"), f"{field}.instructions"),
            "choices": choices,
        }
    if kind == "score":
        _reject_unknown(question, {"type", "name", "instructions", "levels"}, field)
        return {
            "type": "score",
            "name": _name(question.get("name"), f"{field}.name"),
            "instructions": _text(question.get("instructions"), f"{field}.instructions"),
            "levels": _score_levels(question.get("levels"), f"{field}.levels"),
        }
    _fail(f"{field}.type: expected predicate, choice or score")


def _normalize_systemone_question(question, name: str) -> dict:
    field = f"questions.{name}"
    if not isinstance(question, Mapping):
        _fail(f"{field}: expected an object")
    kind = question.get("type")
    if kind == "box":
        _fail(f"{field}: box questions are not supported")
    if kind == "noul":
        _reject_unknown(question, {"type", "name", "instructions", "criteria"}, field)
        instructions = _optional_text(
            question.get("instructions"), f"{field}.instructions", max_bytes=MAX_INSTRUCTIONS_BYTES,
        )
        criteria = question.get("criteria")
        if criteria is not None:
            if not isinstance(criteria, Mapping) or set(criteria) != {"true", "false"}:
                _fail(f"{field}.criteria: expected true and false entries")
            if not all(_is_json_value(value) for value in criteria.values()):
                _fail(f"{field}.criteria: expected JSON values")
        if instructions is None and criteria is None:
            _fail(f"{field}: expected instructions or criteria")
        return {
            "type": "noul",
            "instructions": instructions,
            "criteria": dict(criteria) if criteria is not None else None,
        }
    if kind == "choice":
        _reject_unknown(question, {"type", "name", "instructions", "criteria"}, field)
        criteria = question.get("criteria")
        if not isinstance(criteria, Mapping) or not 1 <= len(criteria) <= MAX_SYSTEMONE_CHOICE_LABELS:
            _fail(f"{field}.criteria: expected a label mapping")
        normalized = {}
        for label, description in criteria.items():
            label = _text(label, f"{field}.criteria label", max_bytes=MAX_LABEL_BYTES)
            if label in normalized:
                _fail(f"{field}.criteria: duplicate label")
            normalized[label] = _optional_text(description, f"{field}.criteria description")
        return {
            "type": "choice",
            "instructions": _optional_text(
                question.get("instructions"), f"{field}.instructions", max_bytes=MAX_INSTRUCTIONS_BYTES,
            ),
            "criteria": normalized,
        }
    if kind == "score":
        _reject_unknown(question, {"type", "name", "instructions", "criteria"}, field)
        levels = question.get("criteria")
        if not isinstance(levels, list) or not 1 <= len(levels) <= MAX_SYSTEMONE_SCORE_LEVELS:
            _fail(f"{field}.criteria: expected a level list")
        normalized_levels = [
            _text(level, f"{field}.criteria[{index}]", max_bytes=MAX_LABEL_BYTES)
            for index, level in enumerate(levels)
        ]
        if len(set(normalized_levels)) != len(normalized_levels):
            _fail(f"{field}.criteria: duplicate level")
        return {
            "type": "score",
            "instructions": _optional_text(
                question.get("instructions"), f"{field}.instructions", max_bytes=MAX_INSTRUCTIONS_BYTES,
            ),
            "criteria": normalized_levels,
        }
    _fail(f"{field}.type: expected noul, choice or score")


def _is_json_value(value) -> bool:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False
    return True


class LiteLLMDecisions:
    """Optional client with explicit budgets and no learning-side effects."""

    def __init__(
        self, config: AutolearnConfig, *, budget_path: Path | None = None,
        transport: LiteLLMTransport | None = None,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
        environ: Mapping[str, str] | None = None, run_key: object | None = None,
    ):
        self._config = config
        self._settings = config.decisions
        self._budget_path = Path(budget_path) if budget_path is not None else None
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._environ = os.environ if environ is None else environ
        # A caller that creates several clients in one process can share a
        # per-run counter. The default keeps clients independent.
        self._run_key = run_key if run_key is not None else object()
        self._lock = RLock()

    def __enter__(self) -> LiteLLMDecisions:
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()

    @property
    def enabled(self) -> bool:
        return bool(self._settings.enabled)

    def decide(self, input, questions: list) -> dict:
        """POST one validated Decisions request and return its validated reply."""
        self._ensure_ready()
        normalized_input = _normalize_decisions_input(input)
        normalized_questions = self._decisions_questions(questions)
        body = {
            "model": self._settings.model,
            "input": normalized_input,
            "questions": normalized_questions,
        }
        self._check_body_budget(body)
        self._reserve()
        _LOG.debug("decisions: request questions=%d", len(normalized_questions))
        try:
            data = self._client().request_json(
                "POST", DECISIONS_PATH, body=body, idempotent=True,
            )
        except LiteLLMError as exc:
            _LOG.debug("decisions: request failed kind=%s status=%s", exc.kind, exc.status)
            raise
        try:
            return _validate_decisions_response(data, normalized_questions)
        except DecisionRequestError as exc:
            raise DecisionResponseError(str(exc)) from None

    def systemone(self, state, questions: Mapping[str, dict]) -> dict:
        """POST one validated System One request and return its validated reply."""
        self._ensure_ready()
        if not isinstance(state, Mapping) and not isinstance(state, list) and not isinstance(state, str):
            _fail("state: expected JSON text, object or list")
        if not _is_json_value(state):
            _fail("state: expected a JSON value")
        normalized_questions = self._systemone_questions(questions)
        body = {
            "model": self._settings.model,
            "state": state,
            "questions": normalized_questions,
        }
        self._check_body_budget(body)
        self._reserve()
        _LOG.debug("decisions: systemone request questions=%d", len(normalized_questions))
        try:
            data = self._client().request_json(
                "POST", SYSTEMONE_PATH, body=body, idempotent=True,
            )
        except LiteLLMError as exc:
            _LOG.debug("decisions: systemone request failed kind=%s status=%s", exc.kind, exc.status)
            raise
        try:
            return _validate_systemone_response(data, normalized_questions)
        except DecisionRequestError as exc:
            raise DecisionResponseError(str(exc)) from None

    def review_need(self, *, pending_reviews: int, observations: int) -> dict:
        """Advisory ranking only: does a reviewer run look worthwhile?

        The returned answer is a hint for a caller such as A13. It is never a
        gate and must not replace the deterministic threshold/budget checks.
        """
        pending_reviews = _bounded_count(pending_reviews, "pending_reviews")
        observations = _bounded_count(observations, "observations")
        questions = [
            {
                "type": "choice",
                "name": "review_need",
                "instructions": (
                    "Should a reviewer spend a run now? Consider whether there is "
                    "enough new evidence to justify the cost."
                ),
                "choices": [
                    {"value": "review", "description": "New evidence merits a run."},
                    {"value": "wait", "description": "Wait for more evidence."},
                ],
            },
            {
                "type": "score",
                "name": "benefit",
                "instructions": "How large is the expected review benefit?",
                "levels": [
                    {"label": "low"},
                    {"label": "medium"},
                    {"label": "high"},
                ],
            },
        ]
        return self.decide(
            f"Pending reviews: {pending_reviews}; observations: {observations}.",
            questions,
        )

    def _ensure_ready(self) -> None:
        if not self._settings.enabled:
            raise DecisionsDisabled("decisions: disabled")
        if self._settings.model is None:
            raise DecisionsNotConfigured("decisions: not configured: decisions.model is unset")
        if self._settings.base_url is None and self._config.litellm.base_url is None:
            raise DecisionsNotConfigured(
                "decisions: not configured: decisions.base_url or litellm.base_url is required"
            )
        key_ref = self._effective_key_ref()
        if key_ref is None:
            raise DecisionsNotConfigured(
                "decisions: not configured: decisions.key_ref or litellm.model_key_ref is required"
            )
        if key_ref.resolve(self._environ) is None:
            raise DecisionsNotConfigured("decisions: not configured: inference credential is unavailable")
        with self._lock:
            with _RUN_LOCK:
                calls = _RUN_COUNTS.get(self._run_key, 0)
            if calls >= self._settings.max_calls_per_run:
                raise DecisionsBudgetExhausted("decisions: per-run call budget exhausted")

    def _effective_key_ref(self) -> SecretRef | None:
        return self._settings.key_ref or self._config.litellm.model_key_ref

    def _client(self) -> LiteLLMTransport:
        if self._transport is None:
            base_url = self._settings.base_url or self._config.litellm.base_url
            proxy = replace(
                self._config.litellm,
                base_url=base_url,
                model_key_ref=self._effective_key_ref(),
                connect_timeout_seconds=min(
                    self._config.litellm.connect_timeout_seconds,
                    self._settings.timeout_seconds,
                ),
                read_timeout_seconds=self._settings.timeout_seconds,
            )
            self._transport = LiteLLMTransport(
                replace(self._config, litellm=proxy),
                key_role="model", sleep=self._sleep, clock=self._clock,
                environ=self._environ,
            )
        return self._transport

    def _decisions_questions(self, questions) -> list[dict]:
        if not isinstance(questions, list) or not questions:
            _fail("questions: expected a non-empty list")
        limit = min(MAX_WIRE_QUESTIONS, self._settings.max_questions)
        if len(questions) > limit:
            _fail(f"questions: at most {limit} questions are allowed")
        result = [normalize_decisions_question(question, index) for index, question in enumerate(questions)]
        names = [question["name"] for question in result if question["name"] is not None]
        if len(set(names)) != len(names):
            _fail("questions: duplicate names")
        for question in result:
            size = _json_size(question)
            budget = min(MAX_WIRE_QUESTION_TOKENS, self._settings.question_budget_tokens)
            if size > budget:
                _fail("questions: a question exceeds the per-question budget")
        return result

    def _systemone_questions(self, questions) -> dict:
        if not isinstance(questions, Mapping) or not questions:
            _fail("questions: expected a non-empty mapping")
        if len(questions) > self._settings.max_questions:
            _fail(f"questions: at most {self._settings.max_questions} questions are allowed")
        result = {}
        for raw_name, question in questions.items():
            name = _text(raw_name, "questions name", max_bytes=MAX_NAME_BYTES)
            if name in result:
                _fail("questions: duplicate names")
            result[name] = _normalize_systemone_question(question, name)
            if _json_size(result[name]) > min(
                MAX_WIRE_QUESTION_TOKENS, self._settings.question_budget_tokens,
            ):
                _fail(f"questions.{name}: exceeds the per-question budget")
        return result

    def _check_body_budget(self, body: dict) -> None:
        limit = min(MAX_WIRE_INPUT_TOKENS, self._settings.context_budget_tokens)
        if _json_size(body) > limit:
            _fail("decisions: request exceeds the context budget")

    def _reserve(self) -> None:
        with self._lock:
            self._reserve_daily()
            with _RUN_LOCK:
                _RUN_COUNTS[self._run_key] = _RUN_COUNTS.get(self._run_key, 0) + 1

    def _reserve_daily(self) -> None:
        if self._settings.max_calls_per_day <= 0:
            raise DecisionsBudgetExhausted("decisions: per-day call budget exhausted")
        today = datetime.fromtimestamp(self._clock(), timezone.utc).date().isoformat()
        calls = 0
        if self._budget_path is not None:
            calls = self._read_budget(today)
            if calls >= self._settings.max_calls_per_day:
                raise DecisionsBudgetExhausted("decisions: per-day call budget exhausted")
            self._write_budget(today, calls + 1)

    def _read_budget(self, today: str) -> int:
        try:
            text = self._budget_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return 0
        except (OSError, UnicodeError):
            raise DecisionsError("decisions: budget state is unreadable") from None
        try:
            state = json.loads(text)
        except (ValueError, RecursionError):
            raise DecisionsError("decisions: budget state is unreadable") from None
        if (not isinstance(state, dict) or set(state) != {"date", "calls"}
                or not isinstance(state["date"], str) or type(state["calls"]) is not int
                or state["calls"] < 0):
            raise DecisionsError("decisions: budget state is unreadable")
        if state["date"] != today:
            return 0
        return state["calls"]

    def _write_budget(self, today: str, calls: int) -> None:
        path = self._budget_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{path.name}.", dir=str(path.parent),
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump({"date": today, "calls": calls}, handle, separators=(",", ":"))
                os.chmod(temporary, 0o600)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError:
            raise DecisionsError("decisions: budget state could not be updated") from None


def _bounded_count(value, field: str) -> int:
    if type(value) is not int or not 0 <= value <= 1_000_000:
        _fail(f"{field}: expected a bounded non-negative integer")
    return value


def _normalize_decisions_input(value):
    if isinstance(value, str):
        text = value.strip()
        if not text:
            _fail("input: expected non-empty text")
        if _utf8_len(text) > MAX_WIRE_INPUT_TOKENS:
            _fail("input: exceeds the context budget")
        return text
    if isinstance(value, list):
        if not 1 <= len(value) <= 32:
            _fail("input: expected between 1 and 32 user messages")
        messages = []
        for index, message in enumerate(value):
            field = f"input[{index}]"
            if not isinstance(message, Mapping):
                _fail(f"{field}: expected an object")
            _reject_unknown(message, {"role", "type", "content"}, field)
            if message.get("role") != "user" or message.get("type") != "message":
                _fail(f"{field}: only user text messages are supported")
            if not isinstance(message.get("content"), str) or not message["content"].strip():
                _fail(f"{field}.content: expected non-empty text")
            if _utf8_len(message["content"]) > MAX_WIRE_INPUT_TOKENS:
                _fail(f"{field}.content: exceeds the context budget")
            messages.append({
                "role": "user", "type": "message", "content": message["content"],
            })
        return messages
    _fail("input: expected text or user text messages")


def _validate_decisions_response(data, questions: list[dict]) -> dict:
    if not isinstance(data, dict):
        raise DecisionResponseError("decisions: response is not an object")
    model = data.get("model")
    if not isinstance(model, str) or not model:
        raise DecisionResponseError("decisions: response model is missing")
    answers = data.get("answers")
    if not isinstance(answers, list) or len(answers) != len(questions):
        raise DecisionResponseError("decisions: response answers do not match the questions")
    normalized_answers = []
    for index, (question, answer) in enumerate(zip(questions, answers)):
        normalized_answers.append(_validate_decisions_answer(question, answer, index))
    usage = _validate_usage(data.get("usage"), required=True)
    return {"model": model, "answers": normalized_answers, "usage": usage}


def _validate_decisions_answer(question: dict, answer, index: int) -> dict:
    field = f"answers[{index}]"
    if not isinstance(answer, Mapping):
        raise DecisionResponseError(f"decisions: {field} is not an object")
    kind = answer.get("type")
    expected_name = question["name"]
    name = answer.get("name")
    if name is not None and (
        not isinstance(name, str) or not name or _utf8_len(name) > MAX_NAME_BYTES
    ):
        raise DecisionResponseError(f"decisions: {field}.name is invalid")
    if expected_name is not None and name != expected_name:
        raise DecisionResponseError(f"decisions: {field}.name does not match the question")
    if kind == "refusal":
        _reject_unknown(answer, {"type", "name"}, field)
        return {"type": "refusal", "name": name}
    if kind != question["type"]:
        raise DecisionResponseError(f"decisions: {field}.type does not match the question")
    if kind == "predicate":
        _reject_unknown(answer, {"type", "name", "probability"}, field)
        return {
            "type": "predicate", "name": name,
            "probability": _probability(answer.get("probability"), f"{field}.probability"),
        }
    if kind == "choice":
        _reject_unknown(answer, {"type", "name", "choice", "probabilities", "confidence"}, field)
        offered = [item["value"] for item in question["choices"]]
        choice = _normalize_choice_value(answer.get("choice"), f"{field}.choice")
        if choice not in offered:
            raise DecisionResponseError(f"decisions: {field}.choice is not an offered value")
        return {
            "type": "choice", "name": name, "choice": choice,
            "probabilities": _validate_probability_list(
                answer.get("probabilities"), offered, field, allow_label=False,
            ),
            "confidence": _optional_probability(answer.get("confidence"), f"{field}.confidence"),
        }
    if kind == "score":
        _reject_unknown(answer, {"type", "name", "score", "probabilities", "confidence"}, field)
        levels = question["levels"]
        score = _number(answer.get("score"), f"{field}.score", 0, len(levels) - 1)
        labels = [level["label"] for level in levels]
        probabilities = _validate_probability_list(
            answer.get("probabilities"), list(range(len(levels))), field, allow_label=True,
        )
        for item in probabilities:
            if not isinstance(item.get("label"), str) or item["label"] != labels[item["value"]]:
                raise DecisionResponseError(f"decisions: {field}.probabilities label is invalid")
        return {
            "type": "score", "name": name, "score": score,
            "probabilities": probabilities,
            "confidence": _optional_probability(answer.get("confidence"), f"{field}.confidence"),
        }
    raise DecisionResponseError(f"decisions: {field}.type is not supported")


def _optional_probability(value, field: str):
    if value is None:
        return None
    return _probability(value, field)


def _validate_probability_list(value, allowed, field: str, *, allow_label: bool) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise DecisionResponseError(f"decisions: {field}.probabilities is missing")
    result = []
    seen = set()
    for index, item in enumerate(value):
        item_field = f"{field}.probabilities[{index}]"
        if not isinstance(item, Mapping):
            raise DecisionResponseError(f"decisions: {item_field} is not an object")
        _reject_unknown(item, {"value", "label", "probability"}, item_field)
        if "value" not in item or "probability" not in item:
            raise DecisionResponseError(f"decisions: {item_field} is incomplete")
        item_value = item["value"]
        if item_value not in allowed:
            raise DecisionResponseError(f"decisions: {item_field}.value is not an offered value")
        key = (type(item_value).__name__, item_value)
        if key in seen:
            raise DecisionResponseError(f"decisions: {item_field}.value is duplicated")
        seen.add(key)
        entry = {
            "value": item_value,
            "probability": _probability(item["probability"], f"{item_field}.probability"),
        }
        if "label" in item:
            if not allow_label:
                raise DecisionResponseError(f"decisions: {item_field}.label is not allowed")
            entry["label"] = _text(item["label"], f"{item_field}.label", max_bytes=MAX_LABEL_BYTES)
        result.append(entry)
    return result


def _validate_usage(value, *, required: bool) -> dict | None:
    if value is None:
        if required:
            raise DecisionResponseError("decisions: response usage is missing")
        return None
    if not isinstance(value, Mapping):
        raise DecisionResponseError("decisions: response usage is not an object")
    _reject_unknown(
        value, {"input_tokens", "input_tokens_details", "output_tokens",
                "output_tokens_details", "total_tokens"},
        "usage",
    )
    result = {
        "input_tokens": _usage_int(value.get("input_tokens"), "usage.input_tokens"),
        "output_tokens": _usage_int(value.get("output_tokens"), "usage.output_tokens"),
        "total_tokens": _usage_int(value.get("total_tokens"), "usage.total_tokens"),
    }
    for key in ("input_tokens_details", "output_tokens_details"):
        details = value.get(key)
        if details is None:
            continue
        if not isinstance(details, Mapping):
            raise DecisionResponseError(f"decisions: usage.{key} is not an object")
        allowed = ({"cached_tokens", "cache_write_tokens"} if key == "input_tokens_details"
                   else {"reasoning_tokens"})
        _reject_unknown(details, allowed, f"usage.{key}")
        result[key] = {
            name: _usage_int(item, f"usage.{key}.{name}") for name, item in details.items()
        }
    return result


def _validate_systemone_response(data, questions: dict) -> dict:
    if not isinstance(data, dict):
        raise DecisionResponseError("decisions: systemone response is not an object")
    answers = data.get("answers")
    if not isinstance(answers, Mapping) or set(answers) != set(questions):
        raise DecisionResponseError("decisions: systemone answers do not match the questions")
    normalized = {}
    for name, question in questions.items():
        normalized[name] = _validate_systemone_answer(question, answers[name], name)
    model = data.get("model")
    if model is not None and (not isinstance(model, str) or not model):
        raise DecisionResponseError("decisions: systemone response model is invalid")
    return {
        "model": model,
        "answers": normalized,
        "usage": _validate_usage(data.get("usage"), required=False),
    }


def _validate_systemone_answer(question: dict, answer, name: str) -> dict:
    field = f"answers.{name}"
    if not isinstance(answer, Mapping):
        raise DecisionResponseError(f"decisions: {field} is not an object")
    kind = answer.get("type")
    if kind != question["type"]:
        raise DecisionResponseError(f"decisions: {field}.type does not match the question")
    if kind == "noul":
        _reject_unknown(answer, {"type", "noul"}, field)
        return {"type": "noul", "noul": _probability(answer.get("noul"), f"{field}.noul")}
    if kind == "choice":
        _reject_unknown(answer, {"type", "choice", "confidence", "probabilities"}, field)
        labels = list(question["criteria"])
        choice = answer.get("choice")
        if not isinstance(choice, str) or choice not in labels:
            raise DecisionResponseError(f"decisions: {field}.choice is not a configured label")
        probabilities = answer.get("probabilities")
        if not isinstance(probabilities, Mapping) or not probabilities:
            raise DecisionResponseError(f"decisions: {field}.probabilities is missing")
        normalized = {}
        for label, probability in probabilities.items():
            if label not in labels:
                raise DecisionResponseError(f"decisions: {field}.probabilities has an unknown label")
            normalized[label] = _probability(probability, f"{field}.probabilities.{label}")
        return {
            "type": "choice", "choice": choice,
            "probabilities": normalized,
            "confidence": _optional_probability(answer.get("confidence"), f"{field}.confidence"),
        }
    if kind == "score":
        _reject_unknown(answer, {
            "type", "score", "confidence", "legend", "probabilities",
        }, field)
        levels = question["criteria"]
        score = _number(answer.get("score"), f"{field}.score", 0, len(levels) - 1)
        legend = answer.get("legend")
        if legend is not None:
            if not isinstance(legend, Mapping) or set(legend) - set(levels):
                raise DecisionResponseError(f"decisions: {field}.legend is invalid")
            legend = {
                label: _optional_text(text, f"{field}.legend.{label}")
                for label, text in legend.items()
            }
        probabilities = answer.get("probabilities")
        if not isinstance(probabilities, Mapping) or not probabilities:
            raise DecisionResponseError(f"decisions: {field}.probabilities is missing")
        normalized = {}
        for label, probability in probabilities.items():
            if label not in levels:
                raise DecisionResponseError(f"decisions: {field}.probabilities has an unknown label")
            normalized[label] = _probability(probability, f"{field}.probabilities.{label}")
        return {
            "type": "score", "score": score,
            "legend": legend,
            "probabilities": normalized,
            "confidence": _optional_probability(answer.get("confidence"), f"{field}.confidence"),
        }
    raise DecisionResponseError(f"decisions: {field}.type is not supported")


def learning_advisory_questions() -> list[dict]:
    """Questions used for the borderline memory-vs-skill second opinion."""
    return [
        {
            "type": "choice",
            "name": "signal_kind",
            "instructions": (
                "Classify the user signal only from the supplied text. Do not infer "
                "a skill or memory decision from it."
            ),
            "choices": [
                {"value": value, "description": description}
                for value, description in _SIGNAL_CHOICES
            ],
        },
        {
            "type": "choice",
            "name": "route",
            "instructions": (
                "As a second opinion, should this signal stay a memory note or become "
                "a reusable skill? The deterministic recurrence rule remains final."
            ),
            "choices": [
                {"value": value, "description": description}
                for value, description in _MEMORY_SKILL_CHOICES
            ],
        },
        {
            "type": "score",
            "name": "evidence",
            "instructions": (
                "How strong is the recurrence evidence? Weak means a single ambiguous "
                "session; strong means repeated, consistent observations."
            ),
            "levels": [
                {"label": "weak", "description": "One ambiguous observation."},
                {"label": "moderate", "description": "Some repetition, still noisy."},
                {"label": "strong", "description": "Consistent repetition."},
            ],
        },
    ]


def learning_advisory_input(signal: str, sessions_count: int, threshold: int) -> str:
    """Bounded synthetic input for the learning advisory; contains no secrets."""
    signal = (signal or "").strip()[:500]
    return (
        f"Learning signal: {signal}\n"
        f"Distinct sessions with this signal: {int(sessions_count)}.\n"
        f"Deterministic minimum for a skill: {int(threshold)} sessions."
    )
