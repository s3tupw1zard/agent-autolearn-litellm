# Optional Decisions and System One (A12)

A12 adds an opt-in advisory client for the two confirmed LiteLLM inference
routes. It is deliberately small: Decisions can classify or rank a signal, but
they never authorize a memory write, a skill creation, an `AGENTS.md` write, a
publication or the A11 recurrence gate. The deterministic learning policy stays
first and remains the only gate.

The implementation is `skills/autolearn/scripts/litellm_decisions.py`. It uses
the existing [`LiteLLMTransport`](transport.md) with the model/inference
credential role. No live LiteLLM call was made for A12; all tests use a
loopback fake server and synthetic payloads.

## Purpose and non-goals

Use Decisions only where a second opinion has a measurable effect on a decision
that is otherwise borderline:

1. **Review need** — is a reviewer run likely to be worth its cost? This is a
   ranking hint for A13, not a trigger.
2. **Signal classification** — correction, preference, workflow or other.
3. **Memory versus skill** — an advisory second opinion for the existing
   memory-vs-skill record.
4. **Evidence confidence** — a coarse score for unclear recurrence evidence.

A12 does not use Decisions for generative work. Skill text, summaries, proposal
text, wiki pages and reviewer output stay generative and keep their existing
paths. There is no chat-model fallback, no classifier-triggered write and no
decision-driven bypass of the recurrence threshold.

## Verified contract

The source evidence is LiteLLM v1.111.0 at tag commit
`e3370c9d6152cc4407a55e06c101e3c7dd4168ab`; see
[the pinned contracts](contracts.md). The client uses only:

- `POST /v1/decisions` (`/decisions`)
- `POST /v1/systemone` (`/systemone`)

Both are authenticated, non-streaming JSON inference routes. The client sends
the configured proxy `model` alias explicitly. TypeSafe is a provider behind
that alias, not a model name the client may assume.

### Decisions

Request:

```json
{
  "model": "<configured alias>",
  "input": "text or user text messages",
  "questions": [
    {"type": "predicate", "name": "optional", "instructions": "..."},
    {"type": "choice", "name": "optional", "instructions": "...",
     "choices": [{"value": "a", "description": "optional"}, {"value": true}]},
    {"type": "score", "name": "optional", "instructions": "...",
     "levels": [{"label": "low"}, {"label": "high"}]}
  ]
}
```

- One to 128 questions per request; answers are in request order.
- Choice values are unique strings or booleans, 2–255 options. Booleans use the
  provider keys `true`/`false`, so a boolean and its text form cannot collide.
- Score levels are 2–10, ordered lowest to highest; the score is the level
  index.
- Box questions, images, assets, audio and video are rejected or omitted in
  this text-only client.
- Response: `{model, answers, usage}`. Answers are typed
  `predicate`/`choice`/`score` plus `refusal`; usage is input/output/total
  tokens with optional cache/reasoning details.

### System One

Request: `{model, state, questions}`, where `questions` is a mapping keyed by
name. The client supports `noul` (instructions or true/false criteria),
`choice` (1–255 named criteria) and `score` (1–10 levels). Box questions are
rejected. Response answers are keyed by name; `usage` is optional. The System
One answer schema has no refusal type.

### Validation

The client validates before the call:

- question count against both the wire limit and `decisions.max_questions`;
- allowed fields and question type;
- non-empty names/instructions/labels and bounded descriptions;
- choice and level counts, uniqueness and boolean/string collisions;
- a compact-JSON UTF-8 byte ceiling for each question and the whole body;
- model alias, origin and inference credential presence.

After the call it validates response type, answer count/order or key set, name
echo, choice membership, probability/confidence range, score index, probability
entries, legend labels and non-negative usage integers. An invalid reply raises
`DecisionResponseError`; a refusal is returned as a typed answer.

Transport failures keep their sanitized `LiteLLMError` kind/status. There is no
retry for an invalid reply. 429, 500, 502, 503, 504, connection failures and
socket timeouts follow the shared transport retry policy; decisions POSTs are
marked idempotent for that purpose. Redirects are not followed.

## Configuration

`litellm.yaml` (or explicit `AUTOLEARN_DECISIONS_*` environment overrides):

| Field | Default | Accepted values |
| --- | --- | --- |
| `decisions.enabled` | `false` | Boolean; opt-in |
| `decisions.model` | unset | 1–200 printable ASCII characters; the deployment alias, for example `go-jev-1.14`. No alias is hardcoded. |
| `decisions.base_url` | unset | HTTPS origin, or loopback HTTP; defaults to `litellm.base_url` |
| `decisions.key_ref` | unset | Inference-role `env:` reference; defaults to `litellm.model_key_ref`. Accepts `AUTOLEARN_LITELLM_MODEL_KEY...` or `AUTOLEARN_INFERENCE_KEY...`, rejects storage/admin/master/ref components. |
| `decisions.timeout_seconds` | `10` | Number, `0.1`–`120`; transport read timeout, also caps the connect timeout |
| `decisions.max_questions` | `4` | Integer, `1`–`128` |
| `decisions.context_budget_tokens` | `4000` | Integer, `1`–`65536`; compact-JSON UTF-8 byte ceiling for the whole request |
| `decisions.question_budget_tokens` | `1000` | Integer, `1`–`32768`; must not exceed the context budget |
| `decisions.max_calls_per_run` | `1` | Integer, `0`–`100` |
| `decisions.max_calls_per_day` | `20` | Integer, `0`–`10000`; persisted in `$AUTOLEARN_HOME/decisions-budget.json` |

The context and question fields are token budgets by intent, but without a model
tokenizer the client enforces them as UTF-8 byte ceilings. A token cannot be
longer than the bytes it is drawn from, so the byte ceiling is conservative: it
may reject text that would fit, but does not overspend the configured budget.
The application defaults are far below the provider limits of 65,536 tokens per
request and 32,768 per question.

`decisions.key_ref` is structurally separate from the storage key. If it is
unset, the model key from `litellm.model_key_ref` is used; the storage key is
never substituted. A missing alias, origin or credential raises a clear
`DecisionsNotConfigured` error before any connection or budget write.

The daily counter is written atomically with mode `0600`. Budgets are reserved
before the HTTP request, so a failed call still consumes one call; this avoids
optimistic overspend. An unreadable or malformed budget file fails closed.
Callers may share a per-process counter through `run_key`; the learning
integration uses one key per `AUTOLEARN_HOME`. Budgets count logical calls:
transport retries within `litellm.max_retries` can add provider attempts that
are not separately counted, so the retry setting is also a cost control.

## Integration points

`_record_skill_decision` in `autolearn.py` keeps computing the deterministic
record first. In LiteLLM mode, when `decisions.enabled` is true and the observed
session count is exactly `threshold - 1` or `threshold`, it makes one advisory
request with three questions:

- `signal_kind` (choice): correction, preference, workflow, other;
- `route` (choice): skill, memory, unsure;
- `evidence` (score): weak, moderate, strong.

The validated result is stored as an `advisory` object in the local
`learning-decisions.jsonl` audit record. It does not change `decision`,
`rationale`, `threshold`, `benefit` or `mode`, and it never creates or patches a
skill. If decisions are disabled, unconfigured, outside the borderline band,
over budget, or fail in transport/response validation, the record is appended
exactly as in A11 and the caller continues.

`LiteLLMDecisions.review_need(pending_reviews, observations)` exposes the review
ranking helper. A12 does not wire it into the JS plugin; A13 can call it after
the existing deterministic threshold, interval and daily-review checks, and must
treat its answer as advisory. The System One route is implemented and tested but
has no learning-loop integration point yet.

## Cost and context comparison

These are synthetic estimates, not measurements. The default advisory request
carries roughly 80 tokens of signal text and 220 tokens of instructions and
choice/level labels, with about 60 tokens of answers: roughly 300–600 tokens per
call. Actual tokenization and provider overhead are unknown until a staging
call.

| Case | Calls | Approximate tokens | Deterministic outcome |
| --- | --- | --- | --- |
| Disabled or not configured | 0 | 0 | unchanged |
| One-off evidence (1 session, threshold 3) | 0 | 0 | memory |
| Borderline (2 or 3 sessions, threshold 3) | 1 | 300–600 | unchanged; advisory attached |
| Clearly recurrent (4+ sessions) | 0 | 0 | skill/patch as before |
| Transport, budget or invalid-reply failure | 1 reserved | 0–600 | unchanged; no advisory |

With the default daily cap of 20 calls, the advisory ceiling is roughly
6,000–12,000 tokens per day. A reviewer run is commonly tens of thousands of
tokens in existing deployments, but A12 has no measured reviewer-token figure
and does not claim one. The cost formula is the alias's input price times input
tokens plus its output price times output tokens; the price and the alias's
actual behaviour are deployment facts, not constants in this repository.

Abort criteria are explicit:

- no verified alias, route grant or inference credential;
- decisions disabled, not configured or over the per-run/per-day budget;
- evidence outside the borderline band;
- input or question over the configured context/question budget;
- a generative task (summary, skill text, proposal, review prose);
- the deterministic decision is already unambiguous.

There is no call merely to label every signal or to fill an audit field.

## Failure and fallback matrix

| Condition | Behavior |
| --- | --- |
| `decisions.enabled=false` | `DecisionsDisabled`; no transport construction, no request, no budget file |
| alias/origin/credential missing | `DecisionsNotConfigured`; no request |
| per-run or per-day cap reached | `DecisionsBudgetExhausted`; no request |
| local skills/memory mode | no advisory request at all |
| 429/5xx/timeout/connection failure | transport retry policy, then the caller keeps the deterministic record |
| invalid request shape | `DecisionRequestError` before the call |
| invalid response shape | `DecisionResponseError`; no retry and no fallback to a chat alias |
| refusal answer | returned as a typed result; it is not a decision |
| advisory present | audit-only; no write, publication or gate is authorized |

## Limits and open risks

- The contract is source-verified, not live-attested. A restricted alias and
  route grant still need staging verification, including provider support for
  choice/score/predicate through the target alias.
- TypeSafe support for choice, score and box is provider/deployment dependent;
  box is intentionally unsupported here. A live refusal or provider error shape
  may require a fixture-backed adjustment.
- The byte ceiling is a conservative proxy, not a tokenizer. It can reject
  valid near-limit text.
- The daily budget is atomic per write but has no cross-process lock. Two
  concurrent processes can race on the same budget file. This is a local
  best-effort guard, not a distributed quota.
- `max_calls_per_run` is shared only when callers pass the same `run_key`. A
  long-lived process does not automatically start a new logical run.
- Advisory results live in the local audit JSONL. They are not centralized,
  not versioned with CAS and not input to the learning loop.
- System One is client-tested only; no learning or reviewer path consumes it.
- The client trusts the proxy to enforce model allowlists and route grants; it
  does not list models or probe permissions.

## A13 handoff

1. Verify the restricted inference key, allowed `/v1/decisions` (and optionally
   `/v1/systemone`) routes, and the target alias in staging with synthetic
   requests. Capture real response fixtures, including refusal and provider
   error shapes, before changing validation.
2. Wire `review_need` only after the existing deterministic review threshold,
   cooldown and daily-review cap. Its answer may rank or defer a run; it must
   not trigger one or bypass a cap.
3. Keep `decisions.enabled=false` as the default. Any enablement is an explicit
   user choice with a cost and fallback policy.
4. Measure actual tokens and alias pricing in staging. Replace the synthetic
   estimates here with observed values only after that measurement.
5. Do not make Decisions authoritative for writes, publications, recurrence or
   `AGENTS.md`. The A11 deterministic evidence remains the gate.
