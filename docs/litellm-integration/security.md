# Security model

Central mode moves data that used to be private to one machine onto a service
you operate. This page states the boundaries that the implementation enforces
and the ones it cannot enforce for you.

## Trust boundaries

|Boundary|Trusted for|Not trusted for|
|---|---|---|
|Local persona files|the user's own machine and account|concurrent writers; there is no cross-process lock for the registry|
|LiteLLM proxy|authentication, authorization, uniqueness, rate limiting|semantic correctness; it has no revision checks and no search|
|Proxy database|durable storage of plaintext values|integrity across two writers; a hard delete leaves no tombstone|
|Model provider behind an alias|answers to explicit questions|writes, publication, budgets or policy decisions|
|Skill content from the hub|exact bytes and archive digest|safety. Every downloaded skill is untrusted input until the approver has reviewed it and the local validator accepted it|

The agent, the CLI and the plugin never hold an administrator key, so they
cannot publish, approve, restore or delete hub content. Those operations belong
to the isolated [approver](approver-deployment.md).

## Learning data is untrusted input

Memory records and skill files are attacker-influenced text as soon as they
cross a device or a user boundary. Recall composition therefore:

- ranks and truncates before rendering, never injects raw remote JSON;
- wraps the snapshot in a single fenced block with an explicit
  `UNTRUSTED_MEMORY` marker, or `UNTRUSTED_MEMORY_STALE` when a cached snapshot
  is served;
- labels synced skill content with `UNTRUSTED_SKILLS` and stale content with
  `STALE_NOTICE`;
- strips control characters, normalizes line endings and bounds every field;
- keeps the deterministic review decision in charge: untrusted text may inform
  a review, but it cannot raise a threshold, authorize a write or approve a
  skill.

Sanitizing is a heuristic, not a sandbox. It reduces prompt-injection surface;
it does not make a hostile memory record safe. The effective control is the
reviewer and approver policy plus least-privilege keys.

## Size and shape limits

|Item|Limit|
|---|---|
|Memory request JSON|64 KiB|
|Memory response|4 MiB|
|Recall context block|3000 characters / 1500-token byte ceiling|
|Central record text|`max_record_tokens` × 4 bytes (default 6 KiB)|
|Review prompt|`max_review_tokens` × 4 bytes (default 24 KiB)|
|Skill archive, compressed|10 MiB|
|Skill archive entries|1000|
|Skill archive unpacked|50 MiB|
|Single skill file|10 MiB|
|Manifest|1 MiB|
|Streamed response|16 MiB|

Oversized input is rejected, not truncated silently, for records and archives.
Review prompts and recall context are truncated by dropping the oldest turns or
the lowest-ranked entries, and the truncation is reflected in the rendered
markers where applicable.

## Secrets

- Configuration stores references (`env:NAME`) only. The loader reads the named
  variable at the point of use and returns a redacted wrapper.
- The reviewer subprocess receives only the credentials its operation needs;
  the approver administrator key and the inference key are not part of the
  agent environment.
- The HTTP client redacts path, query and key material in error messages and
  logs. Tracebacks are expected to contain configuration errors without values.
- The approver logs metadata only: submission identifiers, revisions, catalog
  codes and outcomes. It does not log skill bodies, secrets found in content or
  credentials.
- Do not enable verbose proxy logging of request bodies while memory or skill
  content is sensitive.

## Transport restrictions

- The base URL must be an origin: HTTPS, or HTTP only for loopback development.
  Paths, queries, userinfo and fragments are rejected.
- Requests reject dot segments, authorities, backslashes and control characters
  in the path, so a route cannot be smuggled past the proxy's route
  classification.
- Redirects are not followed. Ambient proxy environment variables are ignored.
- One bounded, keep-alive connection is used; concurrent callers serialize
  through it.
- Every logical request has one monotonic deadline that includes retries.
  Retries apply only to `429`, `500`, `502`, `503`, `504`, connection failures
  and socket timeouts; mutations are retried only when explicitly marked
  idempotent, and uploads are never retried.
- TLS uses the platform trust store. The client does not pin certificates and
  does not enable key logging.

## Local-only files

These files never enter encrypted sync when central mode is active, and the
sync helper fails closed if a manifest would include them:

- `.v2-lifecycle.json`, `.v2-recall.json` – session bookkeeping and recall
  checkpoints
- `.review_ledger.jsonl` – hashed per-location review counts
- `.review_slot*` – concurrency slots
- `.recall` – the bounded recall cache

The review ledger stores hashed location and session identifiers and no review
text, so it can enforce daily budgets without becoming a transcript. Debug logs,
session files, search indexes and snapshots also stay local.

## Approver policy

The approver rejects, among other findings:

- any path outside the manifest and `SKILL.md`, or a `.md` file that is not the
  manifest;
- policy files such as `AGENTS.md`, `CLAUDE.md`, `rules.yaml`,
  `opencode.json`, `.env`, and content under `.github/`, `.claude/` or
  `.opencode/`;
- executable content, risky `verify` commands (never executed by the approver),
  hidden Unicode, embedded secrets and prompt-injection or policy-bypass text;
- a submission whose revision, status, base version or submitter identity
  changed between review and decision.

Publication is a separate administrator action, so a reviewed submission still
has to be published deliberately.

## Residual risks

- A same-user writer can poison the user's own memory lane; the proxy has no
  revision check to detect it.
- The sanitizer is heuristic and the catalog is pattern-based. A sufficiently
  novel injection can pass both.
- Plaintext records and archives are visible to the proxy operator and the
  database.
- Route-level key restriction is a deployment feature; a key that is valid for
  more routes than intended widens the blast radius.
- The client cannot prove that the proxy enforces the documented limits. A
  proxy configured without the limiter changes the failure behavior.

## Incident response

1. Set both backends to `local` to stop central writes.
2. Revoke the storage, inference and approver keys.
3. Export the affected lane; keep the export outside the repository.
4. Inspect the proxy audit log and the approver log for out-of-policy calls.
5. Rebuild the local state from a known-good backup rather than trusting the
   remote copy.
