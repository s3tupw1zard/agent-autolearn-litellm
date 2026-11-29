# Backends

Two independent switches select where memory and skills live. Both default to
`local`, and neither ever falls back to the other at runtime.

|Capability|`local` (default)|`litellm`|
|---|---|---|
|Memory add / remove / strengthen / weaken / list|`memories.jsonl` in the persona directory|`/v1/memory` records plus immutable events|
|Retention scoring and eviction|local scores, soft eviction|scores and eviction expressed as remote events|
|User profile|local profile entries|same records, `type: user`|
|Context composition (`memory compose`)|local Markdown fragments|bounded, sanitized snapshot printed for the plugin|
|Topic scan (`topics scan`)|local session analysis|**not available**; requires local memory|
|Inspector (`ui`)|local views and direct edits|**not available**; fails closed|
|Skill create / patch / list / usage|persona skill tree + `SKILL.md`|Skills Hub submissions; publication requires approval|
|Skill archive|local move to `.archive`|submission withdraw and local deactivation only; no remote delete|
|Skill sync (`skill sync`)|not applicable|authorized download of published, allowlisted skills|
|Curator run|local lifecycle transitions|**not available**; requires local skills|
|Curator status|local state|reports hub-backed state where supported; requires the selected skills backend|
|Wiki, rules, proposals, outcomes, shortcuts, session search|local files and SQLite indexes|unchanged local files; escalation writes become proposals|
|Optional decisions|disabled|advisory model calls when explicitly enabled|
|Legacy encrypted sync|opt-in, end-to-end encrypted|mutually exclusive; remove the sync key during cutover|

## Mixed mode

The switches are independent, so the practical combinations are:

- **local / local** – the default; nothing in this directory applies.
- **litellm memory / local skills** – central recall and memory, skills remain
  in the persona tree.
- **local memory / litellm skills** – central publication and sync; recall
  stays local.
- **litellm / litellm** – fully central; the approver and skill sync become
  part of normal operation.

Mixed mode is supported but has one consequence worth stating: the skills hub
and the memory backend share the storage key, so a compromise of that key
affects both families. Use separate users/teams where your deployment allows
it.

## What "no fallback" means

If the selected backend cannot answer because the key is missing, the proxy is
unreachable and `litellm.offline` is `fail`, the command fails. It does not read
or write the local registry behind your back. This prevents split-brain
learning and silent data loss.

Two bounded exceptions exist, both explicit:

- `litellm.offline: read_cache` may serve a **stale recall snapshot** on a
  connection error, timeout, `429` or `5xx`, for at most one additional TTL
  (maximum 300 s). It never serves cached data on authentication,
  authorization, schema or pagination errors, and never enables writes.
- Temporary write failures are appended to the local [offline journal](migration.md)
  so they can be replayed after connectivity returns. Replay writes to the
  remote backend; it never writes to local storage.

## Runtime differences you will notice

- Recall is injected only by the OpenCode v2 plugin. OpenCode v1 and pi print a
  warning that LiteLLM recall requires the v2 plugin; their other features keep
  working. See [supported versions](supported-versions.md).
- The Inspector, topic scanner and curator run are local-management tools and
  refuse to start in a remote configuration instead of editing a stale local
  mirror.
- Creating a skill in LiteLLM mode produces a **submission**, not a published
  skill. Until the approver publishes it, other sessions do not receive it
  through `skill sync`.
- Skill bytes are validated twice: by the client before upload and by the
  approver before approval. See [security](security.md).
- `skill sync` refuses to run while `AUTOLEARN_SYNC_API_KEY` is set, because the
  legacy encrypted sync and the hub must not both own the skill tree.

## Choosing

Start with **litellm memory / local skills** if you want cross-device recall but
are not ready to operate an approval service. Add the skills backend only after
the approver runs reliably, the allowlist is non-empty and you have rehearsed
`skill sync` with `--dry-run`.
