# Troubleshooting

Start with the two read-only checks; they answer most configuration questions
without touching data:

```bash
uv run skills/autolearn/scripts/autolearn.py memory status
uv run skills/autolearn/scripts/autolearn.py queue status
```

## Configuration and startup

|Symptom|Likely cause|Action|
|---|---|---|
|`memory status` reports "not configured"|`litellm.base_url` missing, or the storage key reference is unset/unusable|Check the YAML, then the environment variable named by the reference. The model key is never a substitute.|
|Loader rejects the whole file and names a field|malformed YAML, duplicate key, unknown key or invalid value|Fix the named field; the loader intentionally fails closed instead of ignoring unknown keys.|
|Loader error names no values|by design|The message never echoes YAML, environment values, paths or key references. Inspect the file yourself.|
|`install.sh` stops: uv is required|a `litellm.yaml` exists or `AUTOLEARN_MEMORY_BACKEND` is set|Install `uv`, or remove the file/variable to stay local.|
|Plugin warns "LiteLLM recall requires the OpenCode v2 plugin"|v1 or pi with a remote memory backend|Expected. Use the v2 plugin for recall; CLI memory commands still work.|
|Curator, `topics scan` or the Inspector refuse to start|these are local-management tools|Switch the relevant backend to `local` to use them; do not expect them to edit a remote lane.|

## HTTP failures

|Symptom|Likely cause|Action|
|---|---|---|
|`401`|key missing, expired or wrong role|Rotate/provision the correct key; the client does not retry `401`.|
|`403`|key not allowed for that route or scope|Confirm the key's server-side grants. The agent key cannot call admin routes, by design.|
|`404` on a memory read|record is invisible to this user/team, not necessarily absent|Check `memory.scope`, the identity labels and the key's user/team. The API hides invisible records as `404`.|
|`409` on a memory create|deterministic key already exists|Expected. The client performs an authorized readback and continues. Two concurrent writers are a staging-open item.|
|`409` on approval or submission edit|revision, status or base version changed|Reload and review again. The approver never retries a `409`.|
|`429`|rate limiter; the hub allows 10 uploads per minute per user|Back off; the client honors `Retry-After`. Reduce upload frequency, not the documented cap.|
|`503` from the hub|no database configured on the proxy|Provision PostgreSQL for LiteLLM before enabling the skills backend.|
|TLS verification error|private CA or intercepting proxy|Install the CA in the platform trust store. The client does not pin certificates and ignores ambient proxy variables.|
|Request failed with a deadline error|the per-request deadline includes retries and is not retried|Raise `litellm.deadline_seconds` only after checking latency; a slow proxy is not fixed by a longer deadline.|

## Recall and context

|Symptom|Likely cause|Action|
|---|---|---|
|No memory context injected|no records for the lane, threshold not reached, or the project label differs|Check `identity.projects`, run a few turns, and confirm with `memory status`.|
|Context says `UNTRUSTED_MEMORY_STALE`|`offline: read_cache` served a snapshot after a transient failure|Restore connectivity; the stale snapshot expires at most one TTL later (≤300 s).|
|Recall is slow|cold cache and paging (up to 33 requests, 240 rows)|Repeated recall within the TTL costs zero requests. Keep `cache_ttl_seconds` at 300.|
|Memory content is cut off|the record or context budget was exceeded|Records over `max_record_tokens` are rejected; the context block is bounded by design. Shorten the record.|

## Offline journal

|Symptom|Likely cause|Action|
|---|---|---|
|`queue status` shows pending entries|the proxy was unreachable during a write|`queue flush` when connectivity is back; entries are re-validated first.|
|Entries turn terminal and are never retried|the proxy answered `401`, `403`, `409` or `422`|Fix credentials, scope or the conflicting record. Rejected entries stay visible for inspection.|
|A write failed with "journal full"|256 pending entries or 4 MiB reached|Flush or discard deliberately; the client refuses to drop writes silently.|
|Pending entries disappeared|7-day expiry|The design expires stale writes. Check the proxy outage window.|

## Approval and sync

|Symptom|Likely cause|Action|
|---|---|---|
|Approver runs but approves nothing|empty allowlist (the shipped file has only comments)|Add the managed skill slugs deliberately. An empty allowlist approves nothing.|
|Approver exits `3`|catalog or archive policy rejected a submission|Run `python -m approver review-archive <zip> --name <skill>` locally to see the findings.|
|Approver exits `1`|configuration error, for example identical admin/submitter keys|Fix references; they must resolve to different values.|
|Approver exits `4`|partial run or network interruption|Retry; state is idempotent per submission and revision.|
|`skill sync` exits `1`|configuration missing|Check `litellm.base_url`, the storage key and the allowlist file.|
|`skill sync` exits `2`|usage error|Check `--dry-run`, `--allow` and the command syntax.|
|`skill sync` exits `3`|archive or manifest integrity failure|The download is rejected; nothing was installed. Inspect the hub version.|
|`skill sync` exits `4`|partial sync or offline mode|Re-run; the last-good state allows recovery.|
|`skill sync` refuses to run|`AUTOLEARN_SYNC_API_KEY` is still set|Remove the legacy encrypted-sync key from the environment. Only one owner of the skill tree is allowed.|
|A published skill never appears|sync has not run, the skill is not allowlisted, or it is tracked as manual/foreign|Run `skill sync --dry-run`, then `--allow <name>`. Manual and foreign skills are never overwritten.|

## Reviews and budgets

|Symptom|Likely cause|Action|
|---|---|---|
|Reviews stop during the day|daily cap, per-project cap, minimum interval or a held slot|Inspect the review ledger and slot directories. Do not raise the cap to finish a loop.|
|A decision call is skipped|daily decision budget reached or decisions disabled|Expected; `decisions-budget.json` is the counter. It fails closed when corrupt.|
|Review prompt is truncated|older turns were dropped to fit `max_review_tokens`|Intentional. Raise the budget only if the review quality matters more than cost.|
|A review changed no skill|one skill change per review; recurrence gate in LiteLLM mode|Expected. A skill needs evidence from three distinct sessions and at most one change per review.|

## Tests

|Symptom|Cause|Action|
|---|---|---|
|6 errors in `test_sync_e2e.py`|Bun missing|Pre-existing and unrelated. Do not install Bun for central mode; the six tests are the legacy encrypted-sync E2E module.|
|3 skipped tests|the staging gate is closed|Expected. See [staging](staging.md) before enabling it.|
|Node test file missing on an older branch|the plugin suite was added later|Run the suites that exist on that revision.|

If a symptom is not listed, check the proxy's own logs first: the client reports
redacted failures, and the proxy knows the authorization and rate-limit reason.
