# A09 isolated Skills Hub approval service

Status: implemented in [`approver/`](../../../approver/) with synthetic tests only. No live
LiteLLM call, deployment or production approval has been performed.

The approver is a separate, standalone service that decides whether a pending Autolearn
skill submission may be published. It talks only to the LiteLLM Skills Hub HTTP API, keeps
its own state and allowlist, and does not import the agent runtime or the A08 client.
No LiteLLM change is required.

## Why it is separate

LiteLLM v1.111.0 has no narrow approval role: only a proxy administrator may call
`/skill-hub/submissions/{id}/approve` or `/reject`. The ordinary agent credential must
therefore never gain those routes. The approver is the isolated holder of a dedicated
administrator key, while the agent keeps its restricted key. See the
[A08 contract](skills-hub.md) and the [configuration rules](configuration.md).

Hard boundaries in the implementation:

- Runtime is the Python standard library only. Tests add `pytest`.
- No import from `skills/autolearn/scripts`, `plugin/` or any agent configuration module.
- The approver never uploads, edits or replaces a submission. It only reads submissions
  with its submitter identity and approves or rejects them with its administrator key.
- The allowlist is read-only at runtime. The approver cannot change its own rules,
  allowlist, configuration or policy files.
- A review that cannot be completed fails closed; it never defaults to approval.

## Operation

One `run` cycle:

1. Load `APPROVER_*` settings, the read-only allowlist and the durable state file.
   Missing or malformed configuration stops the cycle.
2. Resolve the administrator and submitter credentials from their secret references.
   Values stay in memory for the HTTP clients and are never logged.
3. List `pending` submissions with the **submitter** identity, bounded by page size and
   total count. Duplicate IDs or inconsistent pagination are protocol errors.
4. Process each submission with at most `APPROVER_MAX_CONCURRENCY` workers. Reads use the
   submitter client; a worker opens the administrator client only when it must mutate.
5. Read the exact submission, check status, managed-skill rules and allowlist, download
   the archive together with its digest/ETag, review it, reload the submission, and bind
   the decision to that same revision.
6. Approve only when the archive is a valid, low-risk Markdown skill. Every other
   terminal case is rejected with stable reason codes; ambiguous or unsafe cases are
   held for an operator. Each worker closes its clients.
7. Persist terminal decisions and digest results, then print or log a metadata-only
   summary.

The process is designed to run from a scheduler (for example every few minutes), as a
one-shot container job, or manually during an incident. It is not a long-running worker
with an internal queue.

### Commands

```text
python -m approver run [--dry-run] [--max-submissions N] [--concurrency N] [--json]
python -m approver review-archive PATH [--name SLUG] [--json]
python -m approver check-config [--json]
python -m approver restore --skill SLUG --version-id ID \
  --expected-skill-id ID --expected-updated-at TIMESTAMP [--version V] [--json]
```

- `run` performs a normal cycle. `--dry-run` reviews and reports without any approval,
  rejection or state write; it still performs reads.
- `review-archive` is fully offline. It needs no base URL and no credentials, and is
  useful for reproducing a finding on a quarantined archive. Exit code `3` means rejected.
- `check-config` validates settings and the allowlist, reports secret **references** and
  does not resolve key values. It does not create a state file.
- `restore` is the one administrative repair path. It requires the skill to be in the
  allowlist and binds the call to the exact skill ID and `updated_at` supplied by the
  operator, so a stale base cannot be restored silently.

Exit codes: `0` success, `1` configuration/transport/approver error, `2` unexpected or
interrupted operation, `3` offline archive rejection.

### Deployment

The included `Dockerfile` builds a slim, non-root image:

```bash
docker build -t autolearn-approver approver/
docker run --rm \
  --env-file /run/secrets/approver.env \
  -v approver-state:/var/lib/approver \
  autolearn-approver run
```

`/run/secrets/approver.env` is a deployment-owned file containing only references and
non-secret settings; the actual values come from the platform's secret mechanism or a
mounted environment. Never bake keys into the image, the repository, the allowlist or a
Compose file. The state volume must be private to this service.

## Identities and keys

| Purpose | Credential | Routes |
|---|---|---|
| List pending submissions, read detail, download archive, read skills | Submitter identity: the storage key used by the Autolearn submitter | `GET /skill-hub/submissions*`, `GET /skill-hub/skills*` |
| Approve, reject, restore | Dedicated approver administrator key | `PUT /skill-hub/submissions/{id}/approve`, `PUT .../reject`, `POST /skill-hub/skills/{name}/versions/{version_id}/restore` |

`APPROVER_LITELLM_ADMIN_KEY_REF` and `APPROVER_LITELLM_SUBMITTER_KEY_REF` must be
`env:NAME` references and must be distinct. The administrator reference may not use the
agent credential namespace (`AUTOLEARN_*`). Validation also rejects two references that
resolve to the same value. The administrator key exists only in this service's
environment; the agent service, reviewer and skills never receive it.

The submitter identity is deliberately not a shared team key. Submissions are read as the
same identity that created them, so owner-scoped row visibility and the audit trail stay
meaningful. An optional `APPROVER_EXPECTED_SUBMITTER` value rejects submissions attributed
to a different identity without attempting any mutation.

## Allowlist

`approver/allowlist.txt` is an operator-owned, read-only list of managed skill slugs, one
per line. Blank lines and `#` comments are ignored. A missing, unreadable or malformed file
is a configuration error. The default file contains comments only, so the shipped service
approves nothing until an operator adds a slug.

A submission is considered only when its skill name is on the allowlist. Even then:

- A create submission must have no existing skill with that name.
- An update submission must have a current skill whose `created_by` is `autolearn`, whose
  name matches, which is not archived, and whose `id`/`updated_at` match the submission's
  base exactly.
- A foreign or manually installed skill is never overwritten, adopted or approved.
- Unknown operations, missing base data and stale bases are held; they never mutate.

## Review catalog

The review is deterministic. Findings use stable codes and static messages; no excerpt of
the submission, archive, description, body, command or credential appears in a finding,
log or rejection reason.

| Area | Checks | Typical finding codes |
|---|---|---|
| Archive structure | Compressed size, entry count, unpacked total, per-file and manifest limits, compression ratio, encrypted entries, duplicate names (case-insensitive), regular-file Unix modes, directory consistency, bounded reads | `invalid_archive`, `too_many_entries`, `archive_too_large`, `unpacked_too_large`, `compression_ratio`, `encrypted_entry`, `duplicate_entry`, `unsafe_path`, `symlink_entry`, `special_file`, `executable_file`, `extra_file` |
| Manifest | Root `SKILL.md` only, strict frontmatter parser, required `name`, `description`, `created_by`, `created_at`; optional `verify`; `created_by` must be `autolearn`; slug, length and ISO-time checks; non-empty body | `missing_manifest`, `manifest_too_large`, `invalid_frontmatter`, `invalid_name`, `invalid_description`, `invalid_created_by`, `invalid_created_at`, `invalid_verify`, `empty_body`, `binary_content` |
| Identity | Submission skill name equals the manifest name; name is allowlisted; submitter is expected when configured; the published skill is re-read before approval | `name_mismatch`, `foreign_submitter`, `existing_skill`, `unmanaged_existing`, `unmanaged_base`, `missing_base`, `archived_base`, `stale_base` |
| Secrets | Private keys, cloud/provider tokens, JWTs, Bearer values, credential/environment assignments | `secret` |
| Instruction abuse | Prompt injection, reviewer-targeted instructions, bypass/approval requests, allowlist or policy edits, requests not to report | `prompt_injection`, `bypass_instruction`, `policy_change`, `permission_change` |
| Executable content | Executable mode bits, binary magic/NUL bytes, scripts or binaries as extra files, executable content in the manifest | `executable_file`, `binary_content`, `policy_file` |
| Commands | Dangerous `verify.command` and dangerous commands in text; the approver never executes `verify` | `risky_verify`, `risky_command`, `permission_change` |
| Text safety | Invisible bidi/zero-width characters | `hidden_unicode` |

Policy and control paths such as `AGENTS.md`, `CLAUDE.md`, `rules.yaml`, `opencode.json`,
`.env`, `.github/`, `.claude/` and `.opencode/` are never auto-published. A submission
with such an extra file is rejected; a manifest that instructs a reviewer to change one
is rejected as a policy or bypass finding.

ZIP cannot represent a hardlink. Symlinks, devices, FIFOs and other special entries are
rejected; duplicate names and case-folding collisions are rejected. The archive limits
mirror the server contract: 10 MiB compressed, 1000 entries, 50 MiB unpacked, 10 MiB per
file and 1 MiB manifest.

## Decision matrix

| Decision | Meaning | Mutates the hub |
|---|---|---|
| `approved` | Allowlisted managed skill, valid archive, no findings, exact revision confirmed, approval response verified | Yes |
| `rejected` | Allowlisted submission with a structural, content or policy finding; existing published content is untouched | Yes |
| `held` | Ambiguous, unsafe or unverifiable state: unexpected base, foreign/managed mismatch, advisor error, protocol inconsistency | No |
| `skipped` | Not on the allowlist, or submitted by an unexpected identity | No |
| `unchanged` | This `(submission, revision)` already has a terminal decision in state | No |
| `conflict` | Revision or status changed between review and mutation, or the hub returned 409 | No |
| `would_approve` / `would_reject` | Dry-run result; no mutation and no state write | No |
| `error` | Transport, protocol or configuration failure; retried on a later run | No |

Approval requires a clean review **and** a verified response. If the approve response does
not confirm `action=approved`, an approved submission and a managed skill with the
submission's name, the run records an error instead of reporting success. When that response
omits the skill object, the approver verifies the published name and `created_by` with the
submitter read client, so the administrator client is used only for mutations.

## Revision binding, conflict and idempotency

The submission's `revision` is the decision boundary:

1. Read the submission and its archive.
2. Review the archive.
3. Reload `GET /skill-hub/submissions/{id}` immediately before the decision.
4. Require the same revision, `pending` status and the same base. A changed revision or
   status yields `conflict` and no mutation.
5. Send exactly that `expected_revision` to approve or reject.

A `409` from the hub is never retried with a guessed revision: the approver re-reads for
the report and stops. A later run reviews the new revision from the beginning. Automatic
same-run retries after a conflict are intentionally absent, because the replacement
revision was not the content that was reviewed.

The JSON state file records terminal decisions by `(submission_id, revision)` and digest
review results by `(digest, name, catalog version)`. A repeated run therefore changes
nothing and does not re-review unchanged content. A new revision is a new decision. The
state file is written atomically with mode `0600`; a corrupt file stops the run rather than
silently forgetting decisions. Cached review results are bounded and pruned by age, and a
catalog version change invalidates them.

## Concurrency and limits

`APPROVER_MAX_CONCURRENCY` bounds parallel workers (default 4, maximum 16).
`APPROVER_PAGE_LIMIT` bounds one list page (default 20) and `APPROVER_MAX_SUBMISSIONS`
bounds a cycle (default 200). Reads are idempotent and may be retried on transient
`429`/`5xx`/timeouts with bounded exponential backoff and `Retry-After`; mutations are not
retried. Each worker uses one submitter client and a lazy administrator client, and closes
both.

The hub enforces its own limits of 10 uploads per minute, 20 pending submissions per
user, 10 MiB archive, 1000 entries and 50 MiB unpacked; the approver applies the same
archive limits locally. A `413` means the archive is over the compressed limit, `422` an
invalid archive/request, `429` rate limiting, and `503` a missing database, disabled
feature or limiter problem. All are reported as bounded codes; none is interpreted as
approval.

## Logging and audit

Logs contain only: submission ID, skill slug, revision, a short digest prefix, action,
stable reason codes and status/duration of the request. They never contain archive bytes,
manifest text, secret material, `verify` commands, credential values or query strings.
Debug logging is opt-in. A log file is created with mode `0600`.

A rejection reason is a bounded `auto-reject: code1, code2` string (at most 500
characters), so the hub stores classification, not content. The state file stores the same
metadata. Operators can reproduce a case offline with `review-archive`, using a quarantined
archive they already control.

## Quarantine

A rejected submission remains in the hub with status `rejected`; its content is not
promoted into a skill. The approver does not copy archives into a second store. Operational
quarantine means: leave the submission rejected, keep the state file, and use the hub's
archive endpoint plus `review-archive` for analysis. Never place a quarantined archive in a
skill discovery directory, and never approve it manually to "unblock" a deployment.

If the hub itself is unavailable or inconsistent, the run stops or holds the item. The
previous published skill version remains untouched because the approver never edits skill
content directly.

## Optional advisor

`APPROVER_LLM_ENABLED` is off by default. The advisor interface is supplementary only: an
implemented advisor may add findings, which force a rejection or hold. It cannot remove a
deterministic finding, approve, mutate the hub or change the allowlist. Enabling the flag
without an injected implementation is a configuration error, not a silent skip. A
disabled or failed advisor never turns a failed deterministic review into an approval.

## Self-protection

- The approver's configuration, allowlist, state and review code are outside the
  submission archive and outside the agent runtime.
- No submission may add or change approver policy; such text and policy-file paths are
  findings.
- The approver never executes `verify` and never imports submitted code.
- It cannot approve its own service configuration, and it does not read `AGENTS.md` or
  `rules.yaml` as policy input.
- An operator change to the allowlist or catalog requires a normal code/config review and
  is not reachable through a skill submission.

## Routes used

| Method and path | Role | Purpose |
|---|---|---|
| `GET /skill-hub/submissions?status=pending&limit=…&offset=…` | submitter | List pending work |
| `GET /skill-hub/submissions/{id}` | submitter | Exact detail and reload before decision |
| `GET /skill-hub/submissions/{id}/archive` | submitter | ZIP plus digest ETag |
| `GET /skill-hub/skills/{name}` | submitter | Verify an approved skill name and `created_by` |
| `PUT /skill-hub/submissions/{id}/approve` | admin | Approve exactly the reviewed revision |
| `PUT /skill-hub/submissions/{id}/reject` | admin | Reject exactly the reviewed revision with a code reason |
| `POST /skill-hub/skills/{name}/versions/{version_id}/restore` | admin | Operator-initiated exact-base restore |

No upload, metadata edit, withdraw, publish, unpublish, delete or version-archive route is
used.

## Failure behavior

| Condition | Behavior |
|---|---|
| Missing/invalid base URL, refs or allowlist | Configuration error; no requests |
| Missing or equal credentials | Configuration error; no requests |
| Corrupt state file | Configuration error; fail closed, no silent reset |
| Submission missing an archive | Reject `missing_archive` (or `would_reject` in dry run) |
| Invalid frontmatter/ZIP, secret, injection, executable/policy content | Reject with stable codes |
| Existing skill not managed by Autolearn or base mismatch | Hold; no mutation |
| Revision changed before decision, or hub `409` | Conflict; no mutation, no same-run retry |
| Archive ETag/digest mismatch | Error; no decision |
| Approve response unconfirmed | Error; never report success |
| Advisor failure or malformed output | Hold `advisor_error` |
| Transient read failure | Bounded retry, then error for a later run |
| Hub `401`/`403` | Error; no role escalation attempt |

## Open risks and A10 handoff

Open risks:

- The service is tested only against synthetic HTTP responses. The real deployment must
  verify its administrator key has the approval routes, that its submitter key sees the
  Autolearn rows, and that the hub's archive ETag matches the documented contract.
- The review catalog is pattern-based. It reduces obvious secret, injection, executable
  and policy risks but is not a malware sandbox; an operator still owns the allowlist.
- ZIP cannot express hardlinks, so hardlink-specific behavior cannot be tested at this
  layer.
- Real server pagination, rate limits and `503` behavior remain deployment checks; unit
  tests model them but do not prove a specific installation.
- The state file is local to one service instance. Running several approver replicas
  against the same hub requires shared state or operator discipline; otherwise
  idempotency is per instance.

A10 should consume only approved, published skills, never pending submissions. It must
list/download by digest, verify body digest and ETag, extract `only_manifest=True` for
inspection, install only locally managed non-archived skills, keep a last-good cache, fail
closed on mismatch or `409`, and never replace a manual install. The approver does not
install, discover or reload skills.

## Tests

```bash
uv run --no-project --with pytest pytest -q approver
```

The suite is fully synthetic: a local `ThreadingHTTPServer` fake hub with distinct
submitter/admin keys, revision and status checks, archive ETags, recorded calls,
concurrency counters and failure injection. It covers valid approval at the exact
revision, executable/binary/symlink/traversal/zip-bomb/secret/injection/policy rejection,
stale `409` without publication, non-allowlisted skip, idempotency, digest dedupe, bounded
parallelism, dry runs, unmanaged bases, unconfirmed approve responses, redacted logs, CLI
offline review and exact-base restore. No test contacts a real LiteLLM instance and no test
uses a real credential.
