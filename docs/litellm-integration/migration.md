# Migration and offline writes

Switching from local files to LiteLLM is a one-way copy with explicit,
resumable steps. Nothing merges two stores automatically, and no local command
deletes remote data.

## Commands

```bash
# Effective backend, proxy origin, key availability, legacy sync status.
autolearn memory status

# Preview what an import would write; no mutation.
autolearn memory import --dry-run

# Copy the local registry into the configured remote lane.
autolearn memory import

# Export the selected remote lane to a local JSONL file.
autolearn memory export --output memories-export.jsonl

# Inspect or replay temporary writes captured while the proxy was unreachable.
autolearn queue status
autolearn queue flush
```

`autolearn` above means
`uv run skills/autolearn/scripts/autolearn.py`. Import and export are resumable:
records already present with the same deterministic key are recognized, and a
conflict is reported instead of overwritten.

## What is copied

|Local data|Remote representation|
|---|---|
|Memory and user-profile records|base record with `schema_version`, the registry record as metadata and the display text as value|
|Reinforcement, scoring and eviction outcomes|immutable events that reference the base record|
|Topics, provenance, openness and other mutable fields|preserved in the record metadata|
|Pinned state|preserved; pins are not promoted to a server-side feature|

Not copied: inspector views, wiki pages, rules, review ledgers, session-search
indexes, curator bookkeeping and the local Markdown context files. Those stay
local by design ([security](security.md#local-only-files)).

## Cutover checklist

1. Stop agents and reviewers that could write to the persona.
2. In local mode, run a final encrypted sync pull if you use legacy sync, then
   back up the persona directory.
3. Remove `AUTOLEARN_SYNC_API_KEY` from the agent environment. The hub and the
   encrypted sync must not own the skill tree at the same time.
4. Provision the restricted storage and inference keys
   ([permissions](permissions.md)).
5. Write `litellm.yaml` but keep both backends `local` for now.
6. Run `memory status`: it must report the proxy origin and a usable storage
   key.
7. Run `memory import --dry-run` and review the counts and conflicts.
8. Set `memory.backend: litellm` (and `skills.backend` if the approver is
   ready), then run `memory import`.
9. Re-run `bash install.sh` so the local-only `memory.context.md` instruction is
   removed and the v2 recall path is used.
10. Run `queue flush` once, then reload OpenCode. Verify recall with a short
    session in a scratch project.
11. Keep the local files unchanged for a retention period. They are the
    rollback source, not a mirror.

Steps 3 and 9 are the ones people forget; both cause duplicate or stale
context rather than data loss.

## Conflicts

The proxy enforces a globally unique key and has no compare-and-set field. The
client therefore uses deterministic keys and immutable events:

- A create that collides returns `409`; the client performs an authorized
  canonical read and continues from the stored value.
- Mutable fields are merged only where the schema allows it. Text, type and
  topics are immutable; a different local value is reported as a conflict.
- Deletions are hard deletes of the base record and the events it owns. There
  is no tombstone, so a deletion cannot be distinguished from a record that
  never existed.

Import never resolves a conflict silently. A two-writer race, where two
processes create the same deterministic key, is a known open verification item
that only a real deployment can settle.

## Offline write journal

When a write fails with a transient condition (connection error, timeout,
`429` or `5xx`), it is appended to
`${AUTOLEARN_HOME}/.memory-queue/<persona>/writes.jsonl` under a lock, with an
`fsync` after each append.

|Property|Value|
|---|---|
|Maximum pending entries|256 per persona|
|Maximum journal size|4 MiB per persona|
|Expiry|7 days|
|Enqueued|timeout, connection error, `429`, `5xx`|
|Rejected, never retried|`401`, `403`, `409`, `422`|
|Deletes|never queued; a failed delete is reported|

Replay re-validates each entry against the canonical remote state before
writing. `queue status` shows pending and terminal outcomes, so a rejected
entry stays visible instead of disappearing. A full journal or an expired entry
fails the original write rather than dropping it silently.

`litellm.offline` controls recall only; the journal is orthogonal. If you want
no writes attempted at all, keep the backend local.

## Returning to local mode

1. Set the backends back to `local`.
2. Export the remote lane while it is reachable.
3. Import it into the local registry with the explicit install step; there is
   no automatic merge.
4. Decide what to do with the remote records. This repository never deletes
   them.

## Loss of end-to-end encryption

Central mode sends plaintext records, text and metadata to the proxy, which
stores them in its database. The encrypted-sync design does not apply. If
plaintext storage at the proxy is unacceptable, stay in local mode with
encrypted sync instead of enabling LiteLLM memory.
