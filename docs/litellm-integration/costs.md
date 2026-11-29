# Costs and token budgets

Central mode spends tokens on two things: the review model that already runs
locally, and the optional decision model. Recall and memory composition do not
call a language model; they fetch remote records and render a bounded block.
The proxy's embeddings route is not used.

No cost figure in this repository is measured. The numbers below are budgets
and synthetic estimates, and they say what the implementation enforces, not
what your account will be billed.

## What consumes tokens

|Path|Consumer|Budget/setting|
|---|---|---|
|Session review|reviewer model|`max_review_tokens` (default 6000 tokens; enforced as a 24 KiB prompt ceiling)|
|Curator review|curator model|same review budget; LiteLLM mode caps one skill change per review|
|Recall context|no model call|3000 characters / 1500-token conservative byte ceiling|
|Central memory record|no model call|`max_record_tokens` (default 1500 tokens / 6 KiB)|
|Optional decisions|decision alias|`context_budget_tokens` 4000, `question_budget_tokens` 1000, at most 4 questions per call|
|Skill content in a review|reviewer model|bounded by the review prompt budget after truncation|

The review budget is enforced by the plugin before the reviewer is spawned, and
oversized prompts drop the oldest conversation turns first. Memory records that
exceed the record ceiling are rejected rather than truncated.

## Review and recall limits

Local and LiteLLM modes ship different starting values because a central
backend multiplies the cost of runaway loops:

|Limit|Local default|LiteLLM default|
|---|---|---|
|Review threshold (turns before a review)|5|10|
|Max reviews per UTC day|60|20|
|Max reviews per day per project|0 (off)|10|
|Max concurrent reviews|0 (off)|1|
|Minimum interval between reviews|180 s|180 s|
|Review timeout|30 min|30 min|
|Conversation buffer|50 turns|50 turns|

The plugin reads the effective values through
`memory compose --budgets-json`; if the CLI cannot answer, it uses the
conservative fallback rather than the local defaults. The review ledger stores
hashed location and session identifiers and enforces the per-day cap.

## Optional decisions

When `decisions.enabled` is true, the client may ask up to four short questions
once per review run, and at most once or twice per learning event depending on
where the threshold falls. Answers are advisory: they are stored for audit and
never override the deterministic review decision.

|Item|Value|
|---|---|
|Max calls per run|1|
|Max calls per day|20|
|Questions per call|3 (kind, route, evidence)|
|Estimated tokens per call|300–600|
|Estimated tokens per day at the cap|6,000–12,000|
|Daily budget file|`decisions-budget.json`, `0600`, reserved before the call|

The estimate is synthetic. A real provider may charge more, and the proxy may
add its own overhead. The daily counter fails closed when the file is corrupt,
which is intentional: a broken counter must not become an unlimited budget.

## Cost controls, in order of effectiveness

1. Leave `decisions.enabled` false. It is the only optional model spend.
2. Raise `budgets.review_threshold` and lower `budgets.max_reviews_per_day`.
3. Keep `budgets.max_reviews_per_day_per_project` and
   `budgets.max_concurrent_reviews` low; they blunt a looping agent.
4. Keep `litellm.cache_ttl_seconds` at 300 so repeated recall in one session
   makes no additional requests. A fresh cache hit costs zero HTTP requests.
5. Use `memory scope: user`; team scope widens the record set that recall has
   to page through and can increase request count, though not model tokens.
6. Keep `max_review_tokens` at its default; a larger ceiling buys little.

## What the numbers do not tell you

- Token counts are not metered by autolearn. The proxy and provider reports are
  authoritative.
- Recall cost is measured in HTTP requests, not tokens: at most 33 requests and
  240 rows on a cold cache, zero on a fresh hit.
- The number of reviews depends on session length and the threshold, so a daily
  cap is the only reliable bound.
- Latency under load, deadline behavior and the exact `429` shape are open
  staging items ([staging](staging.md)).

## Reducing spend when a budget is hit

A reached budget is a normal outcome: the review or decision is skipped and the
event is recorded. Do not raise the budget to make a loop finish. Inspect
`review_ledger` counts and the decision budget file, find the loop, and fix the
trigger instead.
