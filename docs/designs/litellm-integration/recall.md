# Recall and context composition (A05)

With `memory.backend=local`, the existing composer still writes `memory.context.md`
using the existing ranking and soft character budget. With `memory.backend=litellm`,
`autolearn memory compose` writes a scoped, sanitized context block to stdout.
`--context` supplies optional ranking text. `--session` enables a session snapshot;
omit it to force a live read. OpenCode sends ranking text on stdin.

## Identity and ordering

On a cold read, recall verifies the restricted storage key with `/key/info`.
It requests the selected project and the `global` lane of the **same mapped
persona** over the [A04 memory endpoints](memory.md). In `global` there is only
one scan. Recall rechecks the prefix, exact derived keys, record namespace, active
status, user/team visibility and event ownership on the client. In team scope,
global `type=user` preferences require the authenticated user's own row.
Other visible team memory remains shared in its lane. If `identity.projects`
explicitly maps `global` to a different local persona, the global scan is omitted.

The order is pinned, global preferences, project records, persona-global memory,
then other records. Within each group, greater lexical overlap with the current
context comes first, then reinforcement count and recency. Stable record-ID
hash and text break ties. Dedupe by record ID keeps the highest-ranked copy.
Nothing is embedded or sent to a model to choose records.

A section contains at most **24 complete entries**. The whole fenced block,
including its label and separators, must fit `budgets.context_budget_chars`
(default **3,000**) and `budgets.context_budget_tokens` (default **1,500**).
The token setting is enforced as a UTF-8 byte ceiling, a conservative bound for
byte-based tokenizers that will usually produce fewer actual tokens. Pinned
entries must fit too. Oversized entries are skipped. Text over 4,096 input
characters is not projected into the snapshot. The block is explicitly
untrusted; each entry is a JSON string with escaped backticks. Controls,
recognizable URLs and path forms, common secret formats, and the active
storage credential are removed from the projection before caching or injection
by the shared `privacy.py` sanitizer (A14). The same marker constants are used
for memory and skills, so no second untrusted banner exists.
This is best-effort text redaction; arbitrary unlabeled secrets cannot be
reliably recognized, and fencing does not guarantee model compliance.

## Snapshots and failure semantics

Each lane has at most 16 pages of 16 wire rows (base rows and events combined),
with an empty page required to confirm completion. That permits up to 240
wire rows per lane for a successful snapshot. Project and global together use
**at most 33 HTTP requests** on a miss including identity verification, with no
retries. With one nonempty page per lane it takes 5 calls. The normal socket
limits are capped at 1.5 s to connect and 2 s for reads, with a five-second
deadline checked between requests/pages and an eight-second subprocess timeout
in OpenCode. A pagination or protocol failure cannot publish a partial snapshot.
Offset pagination has no upstream snapshot guarantee under concurrent writes.

A fresh hit makes **zero LiteLLM requests**. The snapshot is keyed by proxy,
credential digest, scope, local and mapped persona, project and session. A
credential rotation changes the cache key; revocation or rebinding of an
unchanged credential is observed on the next live read. Set TTL to `0` to always
revalidate. Snapshots expire after `litellm.cache_ttl_seconds` (default **300**
for LiteLLM memory). The private SQLite cache under `$AUTOLEARN_HOME/.recall`
holds up to 32 sanitized projections. It is disposable. A local CLI mutation
attempt invalidates snapshots, including when its result is ambiguous; a
generation check prevents an overlapping scan from publishing an invalidated
snapshot. Writes elsewhere are observed on TTL refresh.

`litellm.offline=fail` reports a failed live read and injects no stale records.
Explicit `read_cache` instead permits an expired matching snapshot only on
connection/timeout, 429 or 5xx, for at most one extra TTL capped at 300 seconds.
The CLI warns on stderr and labels any stale block. Authentication, authorization,
schema and pagination errors do not allow stale data. A failed remote read
never falls back to the local registry.

## OpenCode V2 and migration

The V2 `context` hook adds the block to the first model dispatch of a session
section. Tool continuations and subsequent turns in the same section do not
get additional copies. A completed `session.compaction.ended` event opens a new
section; the next dispatch recomposes from the current snapshot or a live read.
The block is transient and is not written to the transcript or the shared
`memory.context.md`. The plugin tracks section state in memory, so a service
reload or eviction of an inactive session can start a new section. This hook's
contract follows the [server plugin docs](https://opencode.ai/docs/build/plugins/server/)
and [event schema](https://opencode.ai/docs/openapi.json); lifecycle behavior
is covered with synthetic events.

The default project lane is `location-` plus the SHA-256 of
`ctx.location.directory`. To share a stable project across installations or
match existing `AGENT_PROJECT_NAME` writes, set `options.project` on the plugin
entry in that project's OpenCode configuration. Use the same label when
running CLI writes and imports; reserve `global` for intentionally shared
persona records and the owner's preferences. Do not set one project label
globally across unrelated locations. Persona selection uses the CLI's existing
`.default_persona` and its project-to-persona check. A plugin reload picks up a
backend selection change.

The installer and plugin stop adding the managed local file to plain
`opencode.json` with LiteLLM selected. Remove any equivalent custom instruction
references in JSONC, project configs or globs before cutover. V1 and pi retain
local behavior and do not inject LiteLLM recall. The [A06 cutover](migration.md)
uses matching persona and project labels, leaves the local recall cache out of
migration and sync, and blocks legacy sync in LiteLLM mode.
