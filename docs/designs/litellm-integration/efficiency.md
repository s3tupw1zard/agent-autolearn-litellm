# A14 — Efficiency and privacy

Status: implemented for the local default and the LiteLLM backend. All checks
below are synthetic (fake HTTP servers, temporary homes); no LiteLLM
deployment, Skills Hub or OpenCode event envelope was contacted or captured
live. Everything marked *open* still needs staging evidence.

## Budget matrix

The typed loader (`config.py`) owns defaults, YAML and environment precedence.
The plugin never re-implements it in LiteLLM mode: `memory compose
--budgets-json` returns the effective values, and `plugin/autolearn-core.mjs`
falls back to the conservative LiteLLM values only when that subprocess cannot
answer.

| Limit | Local default | LiteLLM default | Range | Enforced by |
| --- | --- | --- | --- | --- |
| `budgets.review_threshold` (user turns) | 5 | **10** | 0–10000 | V2 lifecycle threshold candidate; V1/pi keep their own trigger |
| `budgets.max_conversation_buffer` | 50 | 50 | 0–10000 | V2 lifecycle `capBuffer` |
| `budgets.max_conversation_bytes` (derived) | unlimited | 24000 (= `max_review_tokens` × 4) | — | V2 lifecycle byte ceiling; drops oldest turns |
| `budgets.min_interval_ms` | 180000 | 180000 | 0–86400000 | JS throttle and wrapper shell gate |
| `budgets.max_reviews_per_day` (all locations) | 60 | **20** | 0–10000 | JS throttle, counted from review files since local midnight |
| `budgets.max_reviews_per_day_per_project` | 0 (off) | **10** | 0–10000 | JS throttle, counted from the local review ledger per UTC day; capped by the global cap |
| `budgets.max_concurrent_reviews` | 0 (off) | **1** | 0–32 | Atomic slot directories under `.review_slot/`; wrapper releases the slot |
| `budgets.review_timeout_ms` | 1800000 | 1800000 | 60000–86400000 | Stale parallel-slot reclaim |
| `budgets.max_review_tokens` | 6000 | 6000 | 1–16000 | Review prompt capped at `× 4` UTF-8 bytes before throttle and spawn |
| `budgets.max_record_tokens` | 1500 | 1500 | 1–16000 | Central memory record text capped at `× 4` bytes; oversized input is rejected |
| `budgets.context_budget_chars` / `_tokens` | 3000 / 1500 | 3000 / 1500 | 1–100000 / 1–16000 | Recall composition; `_tokens` is a byte ceiling |
| `budgets.max_skill_changes_per_review` | 1 | 1 | 0–1 | Reviewer instruction / promotion cap (A11) |
| `litellm.cache_ttl_seconds` | 0 | 300 | 0–86400 | Recall snapshot cache |
| `litellm.connect_timeout_seconds` / `read_timeout_seconds` | 5 / 30 | 5 / 30 | 0.1–60 / 0.1–120 | Socket-level timeouts |
| `litellm.deadline_seconds` | 60 | 60 | 1–3600 | Whole logical request, including retries |
| `litellm.max_retries` / backoff | 2 / 0.5–5 | 2 / 0.5–5 | 0–5 / 0–60 | Transport retry policy |

Legacy flat persona YAML keys are still inherited for the shared budget fields,
so an existing local install that sets `review_threshold: 7` keeps 7 after
switching the memory backend. Local defaults and local behavior are otherwise
unchanged: no per-project cap, no parallel slot, no review truncation and the
old 60-reviews/day ceiling.

## Request deadline (A03 handoff)

`LiteLLMTransport` computes one monotonic deadline per logical request before
the first attempt. It covers every retry, connection, write, header read and
each body read:

- `_connect` clamps the connect timeout to the remaining budget and refreshes
  the socket timeout before every body read.
- A deadline expiry raises `LiteLLMError(ErrorKind.DEADLINE,
  phase="connect"|"write"|"read")`; the message is `LiteLLM: request deadline
  exceeded`.
- `DEADLINE` is never retried. Before a retry sleep the transport checks
  whether `now + max(retry_after, backoff)` would exceed the deadline and
  raises immediately instead of sleeping. A slowly trickling stream therefore
  cannot produce a retry storm.
- Read/connect socket timeouts remain separate and keep their own `TIMEOUT`
  kind; they are not a total-duration bound.

## Review slice accounting and ledger

`plugin/autolearn-core.mjs` keeps one local JSONL line per admitted review in
`.review_ledger.jsonl` (max 2000 lines, mode 0600). Fields: `ts`, UTC `day`,
`project`, hashed `location` (SHA-256, first 16 hex), `messages`, `bytes`,
`tokens` (bytes/4), hashed `session`, `trigger` and the conversation digest. It
never stores message text, paths, session IDs or prompts.

The per-location cap uses this ledger because review files are shared by every
location. The global cap still uses review-file timestamps (local midnight);
the per-location cap uses the UTC day. The two boundaries differ by the local
UTC offset and only matter at the day edge (*open*: align if operators find it
confusing).

When a review exceeds `max_review_tokens × 4`, the header/instructions and the
newest conversation turns are kept, the oldest turns are dropped, and a
`review_slice` observation records message count, bytes, tokens and the limit.
An observation journal entry reports the refusal (`review_throttled`) or the
parallelism pause (`review_paused`).

## Parallelism

With `max_concurrent_reviews: 1` the plugin claims `.review_slot/slot-0` via
`mkdir` before the throttle commits. A second review is refused without
consuming the interval or the ledger, and the turns stay pending for the next
trigger. The claimed slot path is passed to the wrapper as
`AUTOLEARN_REVIEW_SLOT`; the wrapper removes it in its `EXIT` trap. A slot whose
mtime is older than `review_timeout_ms` is renamed away and reclaimed. A
crashed process can therefore block reviews for at most 30 minutes by default.

## Privacy matrix

| Data | Local mode | LiteLLM mode | Notes |
| --- | --- | --- | --- |
| Raw session transcript | OpenCode-owned; only buffered turns | Never written to central memory | Review file receives the current slice and is deleted by stale cleanup |
| Central memory records | JSONL | `/v1/memory` after sanitization | URL/path/secret markers; record byte ceiling |
| Recall output | local composer | sanitized block marked untrusted | `UNTRUSTED_MEMORY` / stale marker; cache stores sanitized projections |
| Skills | local files | Skills Hub archive | Secret-shaped SKILL.md content is rejected before upload; approval treats skills as untrusted |
| Observations | `observations.jsonl`, 0600 | same, local only | Sanitized string fields; no prompts or transcripts |
| Learning decisions | `learning-decisions.jsonl`, 0600 | same, local only | Signal/rationale sanitized and truncated to 500 chars |
| Review ledger | `.review_ledger.jsonl`, 0600 | same, local only | Metadata only; hashed location/session |
| V2 checkpoints | `.v2-lifecycle.json`, `.v2-recall.json` | same, local only | Explicitly outside the encrypted-sync whitelist |
| Review prompts | `reviews/review-*.md`, 0600 | same, local only | Stale cleanup; wrapper streams to the local harness |
| Errors, logs, audit | sanitized by transport | sanitized by transport | Status/kind/phase only; no credentials, bodies or URLs |

`privacy.py` is the shared implementation: it strips Unicode format/control
characters, replaces caller-supplied secrets plus credential-shaped strings,
then replaces URL and path shapes. `sanitize(text, collapse=False)` preserves
whitespace for record bodies; the default collapses whitespace for log-style
text. Markers are exported once (`UNTRUSTED_MEMORY`,
`UNTRUSTED_MEMORY_STALE`, `UNTRUSTED_SKILLS`, `STALE_NOTICE`) and the recall
module aliases them, so no second marker string exists.

Encrypted sync (`SYNC_FILES`) now has an explicit deny list
(`LOCAL_ONLY_FILES` = `.v2-lifecycle.json`, `.v2-recall.json`,
`.review_ledger.jsonl`, `.review_slot*`, `.recall`) and `sync_files()` fails
closed if the lists ever overlap. Push and pull both use the filtered list.

## Verification

- Python: 432 passed, 62 subtests, 6 pre-existing `test_sync_e2e.py` setup
  errors (`bun` absent). New `test_efficiency.py` covers local/LiteLLM defaults,
  overrides, the `--budgets-json` contract, slow-stream deadline and retry
  suppression, central-write sanitization/byte rejection, sync exclusion,
  skill secret rejection and the shared sanitizer.
- Node: `test_curator_trigger.mjs` 60 passed (adds truncation, audit
  sanitization, per-location ledger cap, slot release and subscription types);
  `test_v2_lifecycle.mjs` 22 passed (adds buffer byte ceilings);
  `test_recall.mjs` 5 passed.
- Approver: 84 passed (unchanged).

## Open risks / A15 handoff

1. Deadline, slot reclaim and daily-boundary behavior are synthetic; verify on
   a restricted staging deployment with a deliberately slow proxy upstream.
2. The sanitizer is heuristic. It cannot prove absence of secrets in arbitrary
   prose; server-side policy/quota and least-privilege keys remain required.
3. `max_review_tokens` is enforced as bytes (×4), not with a model tokenizer.
   A15 should compare against the actual reviewer context limit.
4. The local review-file global cap and the UTC ledger cap use different day
   boundaries; align them if operationally relevant.
5. A wrapper that dies before its `EXIT` trap relies on the 30-minute stale
   reclaim. Distributed hosts do not share the slot directory.
6. The plugin's remote budget refresh is asynchronous on session creation and
   after a spawn; a long-lived process may use stale budgets until the next
   refresh. A15 should test a live config edit.
7. No live Skills Hub approval or archive-size behavior was exercised here;
   the secret rejection is a local pre-check only.
8. The LiteLLM budget view is wired into the V2 plugin. The V1 and pi adapters
   still read the flat persona config for thresholds/interval (the wrapper
   throttle and the transport deadline still apply); migrating them is left to
   A15 or a dedicated adapter change.
