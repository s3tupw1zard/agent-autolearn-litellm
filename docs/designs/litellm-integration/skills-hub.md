# A08: LiteLLM Skills Hub

Status: implemented against the pinned `litellm` 1.111.0 source. No live proxy
was called; every wire expectation below is verified against the tagged source
and exercised with a synthetic HTTP server.

The adapter lives in
[`skills/autolearn/scripts/litellm_skills.py`](../../../skills/autolearn/scripts/litellm_skills.py),
the SKILL.md/ZIP contract in
[`skill_manifest.py`](../../../skills/autolearn/scripts/skill_manifest.py), and
the backend selection in
[`storage.py`](../../../skills/autolearn/scripts/storage.py). The pinned route
inventory remains in [contracts.md](contracts.md).

## Scope and non-goals

- `skills.backend: local` keeps the existing filesystem path unchanged.
- `skills.backend: litellm` uses the native `/skill-hub/*` routes only. Paths
  are not prefixed with `/v1`.
- The Anthropic `/v1/skills` API and `POST /skill-hub/skills/import` (remote URL
  import) are deliberately not used. Autolearn only publishes content it built
  itself.
- The agent/reviewer/curator key never approves, publishes, unpublishes,
  deletes or restores. Those operations are exposed by the client but gated
  behind `allow_admin_routes=True`, which only the isolated A09 approver may
  set with its own admin key.
- Approval is A09 work. A08 only creates pending submissions for ordinary
  users and reads their status.

## Published SKILL.md contract

Autolearn publishes exactly this frontmatter:

```yaml
---
name: example-skill             # [a-z0-9]+(?:-[a-z0-9]+)*, <= 64
description: "..."              # non-empty, <= 1024 characters
created_by: autolearn
created_at: "2026-01-01"         # ISO date or timestamp
verify:                         # optional
  command: "pytest -q"
  expect_exit: 0
---
```

- The Markdown body after the closing `---` is kept byte-for-byte. No blank
  line is added, removed or reflowed.
- Unknown frontmatter fields, including `claims`, are rejected. Claims are
  derived locally by `falsify.py` from `verify:` or the test suite.
- Output is deterministic: fields are emitted in the order above and scalar
  values are JSON-quoted YAML strings. `project_skill()` is idempotent.
- `description` is validated after YAML parsing, so the existing block scalar
  writer stays compatible. Quoted and unquoted ISO `created_at` values are
  normalized to a string.

The archive is a reproducible ZIP:

- one root entry, `SKILL.md`;
- entries sorted and written with the fixed timestamp `1980-01-01T00:00:00`
  and Unix mode `0644`;
- deflate level 9, so identical input produces identical bytes and digest;
- client-side limits match the proxy: 10 MiB compressed, 1000 entries, 50 MiB
  unpacked, 10 MiB per file, 1 MiB manifest.

Downloaded archives are validated before use: ZIP structure, entry names
(no absolute paths, backslashes, drive letters or dot segments), duplicate
names (case-insensitive), encryption, entry type, per-entry and total size, and
a root `SKILL.md`. Automatic publishing and managed installs use
`only_manifest=True`, which rejects any supporting file. `/content` is fetched
and parsed with the same expected name.

## Verified route matrix

All paths are relative to the configured proxy origin, with
`versioned=False`. `Bearer` is the configured restricted storage key.

| Route | Auth | A08 use |
|---|---|---|
| `GET /skill-hub/skills` | user | list visible skills; query/tag/scan filters and sort fields; own `next_offset` cursor |
| `GET /skill-hub/skills/{name}` | user | read metadata, including the `updated_at` revision |
| `POST /skill-hub/skills/upload` | writable user | create; multipart `file`, optional `version`; member result is `pending_review` |
| `PUT /skill-hub/skills/{name}` | writable user | metadata edit; `expected_updated_at` required by the client |
| `PUT /skill-hub/skills/{name}/upload` | writable user | replacement ZIP; multipart `file`, optional `version`, required `expected_updated_at` |
| `GET /skill-hub/skills/{name}/content` | user | read the original Markdown for `skill patch` |
| `GET /skill-hub/skills/{name}/archive` | user | download; optional `digest` filter; ETag and body digest verified |
| `GET /skill-hub/skills/{name}/downloads` | user | raw download metrics; exposed, not used by the CLI |
| `GET /skill-hub/skills/{name}/versions` | user | version history; own `next_offset` cursor |
| `GET /skill-hub/skills/{name}/versions/{version_id}` | user | one version |
| `GET /skill-hub/skills/{name}/versions/{version_id}/archive` | user | retained ZIP; ETag and digest verified |
| `POST /skill-hub/skills/{name}/versions/{version_id}/restore` | admin | gated; requires `expected_skill_id` and `expected_updated_at` |
| `POST /skill-hub/skills/{name}/publish` | admin | gated |
| `POST /skill-hub/skills/{name}/unpublish` | admin | gated; keeps explicit grants |
| `DELETE /skill-hub/skills/{name}` | admin | gated; 204 |
| `GET /skill-hub/submissions` | owner/admin | own submissions, or all for admins; `has_more` cursor |
| `GET /skill-hub/submissions/{id}` | owner/admin | detail with `current_skill` |
| `GET /skill-hub/submissions/{id}/archive` | owner/admin | pending ZIP; ETag verified |
| `PUT /skill-hub/submissions/{id}` | owner | metadata edit with exact `expected_revision` |
| `PUT /skill-hub/submissions/{id}/upload` | owner | replacement ZIP with form `expected_revision` |
| `PUT /skill-hub/submissions/{id}/withdraw` | owner | withdraw with exact `expected_revision` |
| `PUT /skill-hub/submissions/{id}/approve` | admin | gated; exact `expected_revision` |
| `PUT /skill-hub/submissions/{id}/reject` | admin | gated; exact `expected_revision`, optional reason |
| `POST /skill-hub/skills/import` | writable user | not used |

Version IDs are opaque identifiers and are not SemVer or submission revisions.
Submission revisions start at `0`; omitting `expected_revision` is treated by
the proxy as `0`, so the client always sends the exact revision it last read.

## Flows

### Create

1. `autolearn skill create` (and verified proposal promotion) generates the
   existing Markdown template.
2. The backend validates the name and frontmatter, builds the deterministic ZIP
   and calls `POST /skill-hub/skills/upload`.
3. A proxy admin gets a published skill. An ordinary writable user gets
   `{status: pending_review, submission_id, proposal}`; A09 must approve it.
4. The local `.usage.json` entry is still written by the CLI. A pending create
   prints `Submitted skill for review: …`; a published create prints
   `Uploaded skill: …`.
5. No local `SKILL.md`, archive move or discovery symlink is created in remote
   mode. The wiki may still write the local `PURPOSE.md`. Promotion of verified
   proposals goes through the same backend, so it also uploads instead of
   writing `SKILL.md` locally.

### Update

1. `read` fetches `/content`, validates it and returns the Markdown.
2. `replace` fetches `GET /skills/{name}` for the current `updated_at`.
3. It builds the new ZIP and calls `PUT /skills/{name}/upload` with that exact
   `expected_updated_at`.
4. A stale value yields 409 and `SkillsConflictError`; no blind retry or
   overwrite is attempted.
5. A member update is again a pending submission. A published update prints
   `Uploaded skill update: …`; a pending one prints
   `Submitted skill update for review: …`.

Metadata edits use the same revision token. `keywords` are sent as a list;
`version` must be valid and higher for an update (the proxy enforces it).

### Archive and restore

`LiteLLMSkillsBackend.archive()` deactivates the skill locally: the CLI marks
the usage entry `state: archived` and removes the discovery link. It does not
call an admin route and does not change hub visibility, so a later A10 sync
must skip archived entries. Remote `unpublish`, `delete` and version `restore`
are available only through the admin-gated client.

### Pagination

The Skills Hub has two different pagination contracts:

- skill and version lists return `next_offset`; the client requires it to be an
  integer strictly greater than the current offset, rejects an empty page that
  claims another page, stops on `null`, and caps a walk at 100 pages;
- submission lists return `has_more`; the client advances by
  `offset += len(page)`, never feeds `has_more` into `next_offset`, rejects an
  empty page with `has_more: true`, and rejects repeated IDs.

No snapshot or de-duplication is claimed beyond the duplicate check.

## Limits, errors and offline behavior

| Condition | Behavior |
|---|---|
| backend `litellm`, no usable storage credential | `ConfigError: skills LiteLLM backend not configured: storage credential is unavailable` before any local initialization; no fallback |
| backend `litellm`, no base URL | `… base URL is missing` |
| 400/422 | clear invalid metadata/archive error; no retry |
| 401/403 | clear rejected-key or insufficient-role error; no retry |
| 404 | `FileNotFoundError` for content/replace, `SkillNotFoundError` for client lookups |
| 409 | `SkillsConflictError`; reload and retry manually |
| 413 | archive larger than 10 MiB |
| 429 | upload/list rate limit; `Retry-After` surfaced. Raw uploads are never retried; GETs may use the transport retry policy |
| 503 | database or default v3 rate limiter missing; reported as unavailable |
| 5xx/connection | transport policy; mutations are sent with `idempotent=False` |
| malformed JSON/ETag/digest | `SkillProtocolError`, fail closed |

Errors never include the key or a skill/version identifier. Transport DEBUG
logs use the redacted `/…` path. Server error bodies are not echoed.

## What stays local

- `.usage.json`, including `created_by`, `promoted_from`, counts, state and
  archive timestamps;
- `PURPOSE.md`, `proposals.json`, `verdicts.json` and wiki provenance;
- install roots such as `~/.agents/skills` (A10 owns managed installation);
- session data, recall indexes and all other persona files.

A skill is **managed** only when its local usage entry has
`created_by: autolearn`. `tracked-manual` or unknown entries are never uploaded,
replaced, archived remotely or synced. A local manual skill is never
overwritten by a hub download.

## A09 handoff: isolated approver

- Construct `SkillsHubClient(config, allow_admin_routes=True)` with a separate
  admin credential; the agent config must not contain it.
- Reload `GET /submissions/{id}` immediately before review; bind the decision to
  that submission's exact `revision` and, for restore, the skill's exact
  `id`/`updated_at`.
- `approve_submission`/`reject_submission` send only the reviewed revision.
  A 409 means the submission changed; restart the review from the reload.
- The approve response returns the published skill; verify it before reporting
  success. Rejection can carry a bounded reason.
- `restore_version` requires the exact published base; do not restore from a
  stale list page.

## A10 handoff: managed sync and install

- List with `list_skills`, filter locally and use `download_archive(name,
  digest=published_digest)`; verify the returned body digest and ETag.
- Extract with `extract_skill_archive(..., only_manifest=True)` for managed
  skills; never unpack arbitrary paths into an install root.
- Install only for local managed, non-archived entries; keep a last-good cache
  and fail closed on digest mismatch or 409.
- Never replace a manual/foreign install. A10 owns atomic replacement,
  cache invalidation, reload timing and recovery behavior.

## Deployment gates and open risks

Before any live use, confirm: a connected database, the default v3 rate limiter,
the per-user upload and pending-submission caps, the allowed route list,
private/disabled visibility, and role-separated keys (restricted user for the
agent, admin only for A09). None of these were verified against a running proxy
in this package.

Remaining risks:

- `updated_at` is an exact equality token, not a content hash; a proxy clock or
  serialization change can cause a 409 that requires a reload.
- A pending create is not readable through `/content` until approved; `skill
  patch` before A09 approval fails with "not found" instead of editing the
  pending submission. Editing submissions is available to A09/client code but
  is not wired into the CLI.
- Submission ordering is assumed stable for `has_more`; there is no snapshot.
- `updated_at` may be absent on legacy rows; replace fails closed.
- Hub downloads are recorded as download events by the proxy; calls made by
  sync contribute to that metric.
- No semantic search, upload resumption or cross-writer CAS exists.
