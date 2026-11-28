# Memory migration and offline operations (A06)

`memory.backend: local` keeps the local registry authoritative and allows
legacy encrypted sync. `memory.backend: litellm` makes scoped A04 memory
authoritative. Reads and writes never fall back to the local registry. The
[A05 cache](recall.md) is a bounded local recall view; queued writes do not
appear in recall until the proxy confirms them. Existing learning still uses
the memory, user and retention commands; curator, Inspector and topic scan
retain their A04 local-only restriction.

**The security models differ.** Legacy Autolearn sync encrypts file contents
on the client using AES-256-GCM and decrypts on another client. LiteLLM receives
memory text and metadata in plaintext at the proxy, even over TLS. The proxy,
database and operators are within the trust boundary. The journal and exported
JSONL also contain plaintext and must be protected as local memory data. Raw
sessions, observations, review logs, indexes and recall caches are not
imported or queued for LiteLLM; no cache or journal belongs to the legacy sync
file allowlist.

## Commands

Use `autolearn memory --persona <name> …` or
`autolearn queue --persona <name> …` to select a persona. The CLI otherwise
uses the machine default. Set `AGENT_PROJECT_NAME` to the project's
OpenCode V2 `options.project` or its A05 `location-…` label; the CLI default is
`global`.

| Command | Effect |
|---|---|
| `autolearn memory status` | Local JSON: effective backend, scope, persona mapping, selected project, legacy-sync state and queue summary. This does not probe the proxy. |
| `autolearn memory import --dry-run` | Read the local `memories.jsonl` and the authorized remote lanes. Report `would-create`, `identical`, `conflict` and `error`. Writes neither local nor remote state; a configured proxy and restricted key are still required. |
| `autolearn memory import` | With LiteLLM selected, import bases through A04 and read each new record back. Report `created`, `identical`, `conflict` and `error`; the exit code is 1 if any row conflicts or fails. |
| `autolearn memory export --output <new-file>` | Read all materialized records in the selected persona/project lane, including evicted entries, and write a private JSONL file. The command requires LiteLLM mode; it never overwrites an existing path or installs the result into the registry. |
| `autolearn queue status` | Local JSON: pending and expired entries, oldest age, journal size and limits, and lifetime outcome counts for the journal. |
| `autolearn queue flush` | Verify the configured proxy and key identity, then replay pending writes oldest first. Report IDs, outcomes and queue counts; exit 1 for an outcome other than `applied`. Requires LiteLLM mode. |

Import reads registry JSONL rather than triggering legacy Markdown conversion.
Initialize old Markdown-only stores locally before planning migration. All
fields, including history, status and unknown fields, are compared in canonical
form after labeling. The selected persona's configured mapped label replaces
the local label; foreign persona labels are errors. An explicit portable
project label is preserved; an unlabeled user preference goes to `global`, and
other unlabeled rows go to the chosen project. The A04 project-to-persona
mapping still applies. If an old registry mixes unlabeled project memories,
assign their lanes explicitly before migration.

Imports are resumable: an identical remote record is a no-op, even after an
interrupted run, and different content at the same key is reported, never
merged or overwritten. Omitted local entries never cause remote deletion.
Reports include issue line numbers and status without memory text. Resolve
conflicts against the source and an authorized export; any deletion requires
an explicit memory command.

## Offline journal

The journal is local per persona (`$AUTOLEARN_HOME/.memory-queue/<persona>/writes.jsonl`), with an
exclusive file lock, append-and-sync records and acknowledgements, and atomic
compaction of acknowledged entries into counters. It accepts at most 256
pending writes and 4 MiB per persona. Entries expire after seven days and
are acknowledged without replay during a flush. A full journal fails
visibly rather than dropping a pending write.

Only a timeout, connection failure, HTTP 429 or HTTP 5xx can enqueue a
write. A queued write is reported separately from remote success. The journal
stores the exact base or event, not a command to rerun. Events preserve
generation, parent heads and deterministic keys; replay checks the verified
origin, persona/project routing and user/team binding before writing. Identical
committed rows are acknowledged without another POST. A changed generation,
incompatible causal head or differing row at that key is a conflict. There is
no retry/queue for HTTP 401/403/409/422; if one is returned during replay, the
entry becomes `rejected` (409 is `conflict`) and that flush stops. Temporary
failures (`retry-later`) leave the head pending; changed configuration or key
identity (`blocked`) also leaves the head intact. Inspect the report before
flushing the remainder. The queue does not dispatch itself.

An offline create can be prepared if the process already verified its
identity or the same credential has a prior verification in the local
journal. A cold client without a verified binding fails visibly. An append
or merge can be queued once its base generation and causal parents are known;
if the proxy fails before those reads, the command fails and must be retried.
The sanitized recall cache is not a source of write state. Deletes are never
queued. Live cross-process writes and hard deletes are not ordered by the
queue; drain and reconcile it before coordinated deletes, migration or export.

## Cutover and return to local

1. Stop learning writers and legacy sync schedulers on every participating
   installation. If needed, make the last encrypted pull in `local` mode,
   then back up the completed local registry. Remove `AUTOLEARN_SYNC_API_KEY`
   from the environments that will run LiteLLM. Selecting LiteLLM blocks
   legacy `sync push` and `sync pull` (including wrapper invocations) before
   file transfer; a legacy key in the same process also blocks remote memory
   access. This guard is per invocation, not a lock across devices or versions.
2. Configure the restricted storage key, origin and stable identity labels
   following [A04](memory.md). Check the effective selection with
   `memory status`. Run `memory import --dry-run` and resolve issues.
3. Set `memory.backend: litellm`, run `memory import`, resume as necessary,
   and inspect `queue status` / `queue flush` before resuming writers. Verify
   the final import counts and selected lanes. Reload OpenCode after the
   backend change and check the [A05 instruction setup](recall.md).
4. To return to local, stop writers and reconcile the queue while LiteLLM
   remains selected. Export each required persona/project lane to a fresh
   file and verify the output. Keep the old registry backed up and explicitly
   install the verified data into the intended local persona registry.
   Local registry IDs are not project-scoped: resolve duplicate IDs before
   combining lanes. Then set `memory.backend: local` and reload the clients;
   restart legacy sync only after deciding which replica to keep. A config
   change alone exposes the previous local files and sync state; it neither
   exports nor reconciles data.

LiteLLM offset pagination provides no snapshot; keep writers stopped while
exporting or importing and respect A04 row and request limits. A07 can reuse
the verified scope, canonical readback and single-authority cutover for
approved compact knowledge after it defines its own ownership and record
types. Raw input, local indexes and runtime caches stay local.
