# A07 knowledge scope: what is centralized, what stays local

This document is the approved taxonomy for the A07 catalog: preferences, behavioral
rules, problem patterns, wiki, skill candidates, reinforcement, retention, curator
data and decisions/outcomes. It decides, per category, whether the data belongs in
the LiteLLM memory backend, in the Skills Hub (A08), stays local, or is not
synchronized at all. The source inventory with file:line anchors is
[A01](README.md); this document does not repeat it, it builds on it.

Verified baseline: branch `feature/litellm-integration` at the A06 cutover
(`docs(designs): document memory migration and offline operations`). All
statements below were checked against that code; anything not yet implemented is
marked as a follow-up, not as behavior.

Binding user decisions applied here:

- Memory scope is `user` (default) or `team`, configurable (`memory.scope`); the
  principal comes from `/key/info`, never from configuration.
- Parallel writers produce immutable events with deterministic keys; no CAS, no
  last-write-wins, no full overwrite (A04 event model).
- The auto-approver is A09; no admin/master keys ever live in the agent.
- No semantic search is assumed anywhere; ranking stays local (A05).
- No double storage: a data family has exactly one authority per mode. In
  litellm mode the memory families never write the local `memories.jsonl`, and
  the legacy sync commands (`sync push`/`sync pull`) are blocked by
  `require_legacy_memory` (`autolearn.py:740–743`, called at `2297–2299` and
  `2363–2365`). The inverse guard also holds: configuring the legacy sync
  (`AUTOLEARN_SYNC_API_KEY`) makes `require_no_legacy_sync`
  (`autolearn.py:735–738`) refuse litellm memory instead of letting both modes
  write.

## Decision matrix

| Category | Source today | Target in litellm mode | Rationale | Migration | Privacy / scope | Failure behavior | Follow-ups |
|---|---|---|---|---|---|---|---|
| Preferences (user profile, `type=user`) | `P/memories.jsonl` rows, CLI `user add/remove/list` (`autolearn.py:1040–1064`) | **Central: memory backend** (implemented A04–A06) | Already typed registry records; the backend models them losslessly with the existing fields and owner checks. | A06 `memory import` routes unlabeled `type=user` rows to the global lane (`memory_migration.py:36`); canonical readback makes retries safe. | Scope `user`: own `user_id` namespace, global lane. Scope `team`: same-team reads, only the owner writes; recall shows global `type=user` rows only to their owner (`litellm_memory.py:346–368`). | Offline: exit 1 plus persistent queue journal, replayed via `queue flush`; permanent rejections (401/403/409/422) are surfaced, never dropped. | None. |
| Reinforcement (`reinforcements`, `last_reinforced`) | Registry fields, CLI `strengthen`/`weaken` (`autolearn.py:908–949`), shift auto-reinforce | **Central: memory backend** (implemented) | Already registry fields; reinforce is a day-unique event (`litellm_memory.py:550–560`), weaken is a causal field event (`562–572`), so parallel writers conflict visibly instead of losing updates. | Same import path as records; reinforcement history rides the record metadata. | Owner-only mutations in team scope; the event log preserves who reinforced when. | Offline: queued and replayed in order; a divergent concurrent write yields 409, deliberately not merged away. Auto-reinforce via `topics scan` is a local-only command and does not run in litellm mode. | A11 decides whether the curator consumes reinforcement in remote mode. |
| Retention (`retention_score`, `tier`, `scored_at`, `status`, `evicted_at`) | `retention.py` scoring writes through the registry (`score_all` 88–101, `evict` 121–133) | **Central: memory backend** (implemented) | All retention fields are `_MUTABLE` record fields (`litellm_memory.py:24–28`), so scoring and eviction are ordinary causal merge events; eviction is a status change, not a deletion. | Score fields import with the record; no separate migration. | Same record scope as the owning memory; team scope: owner-only writes. | Offline: queued; scoring is re-runnable and idempotent per field. Hard deletes happen only through explicit `memory remove`, never through retention. | None. |
| Behavioral rules (`~/.agent-improvement/rules.yaml`, `AGENTS.md`) | `improve.py` observe/escalate/confirm (`RULES_FILE`/`LOCK_FILE` 39–40, `FileLock` 127, `written_to` 443–445, 482–484), `AGENTS.md` patching | **Local** | Rule records embed machine-local absolute `written_to` paths and lock state; `AGENTS.md` patches carry instruction authority. Centralizing would replicate stale paths and silently grant learned text authority on other machines. A01 already requires: text learned as data must not acquire authority. | None; rules are per-machine by design. | Rules may reference local conversations; a central copy would leak machine layout and instruction authority. | Never remote, so no remote failure mode; the store keeps its own `FileLock`. | A11: route remote-mode rule effects as proposals only. |
| Problem patterns (wiki `patterns/*.md`, `index.md`) | `wiki.py` write/update (`write_pattern` 152–180, `update_pattern` 183–215, `upsert_index_entry` 227–241); reviewer may edit directly (`references/reviewer.md:162–174`) | **Local** (taxonomy pending) | The memory record schema has no pattern record type: Markdown section structure (Trigger, Root cause, Resolution, Evidence, trailing `Updated:`), the line cap (`wiki.py:137–144`), consolidation tombstones and index/log provenance have no lossless central representation. Mapping a pattern body into a memory `text` row would drop that structure and its provenance. | None until a pattern record type is designed and approved. | Patterns summarize observed behavior; review-level excerpts are already redacted locally. | Never remote in this package; the wiki keeps its local atomic writes. Direct reviewer edits bypass the CLI, so a mirror would drift anyway. | A11 must first design and approve a record type and route direct reviewer/curator wiki writes through it. |
| Wiki renderings and ledgers (`logs.md`, `skill-impact.md`, `context.md`, `consolidated/`) | `wiki.py` append/compose (`append_log` 315, `append_skill_impact` 281, `compose_context` 367–405), curator consolidation | **Local** | Append-only evolution log, harness-only impact ledger and derived renderings; all are rebuildable from patterns plus the log. Centralizing derived views duplicates data without a conflict contract for append-only streams. | None; rebuild locally. | Renderings repeat pattern content at lower fidelity. | Never remote. | None (follows the patterns decision). |
| Skill candidates (`P/proposals.json`) | `proposer.py` scan/verify/confirm/dismiss (`PROPOSALS_FILE` 37, `scan` 218–299), promotion in `autolearn.py` | **Local**; the *promoted result* goes to the **Skills Hub in A08** | Proposals embed local session IDs and verdict provenance that are meaningless centrally; the recurrence gate is local analytics. The promoted `SKILL.md` is the compact, typed, human-approved artifact, so it is the only centralizable piece. | None for the proposal file; promotion into the hub is A08 work with A09 approval. | Request summaries are conversation-derived; they stay local until promoted. | Never remote in this package; promotion failures are local. | A08 (hub submission), A09 (approval gate). |
| Curator data (`.curator_state.json`, `observations.jsonl`, `P/reviews/*.md`, locks/gates) | Plugin appends, reviewer CLI `log review-complete` (`autolearn.py:1892–1927`), curator state | **Local** | Runtime state (last-run, cooldowns, wrapper gates, locks) is single-host coordination. Observations and reviews contain redacted conversation excerpts, and A06's security model already notes LiteLLM holds plaintext; centralizing them would move private content out of the encrypted-sync regime for no learning gain. | None; `curator run`, `topics scan` and `ui` are local-only commands and fail closed in litellm mode. | Redacted excerpts are the most privacy-sensitive family in the catalog. | Local-only by construction; the curator never contacts the backend. | A14 owns privacy budgets; A11 owns routing if a compact approved subset is ever promoted. |
| Decisions/outcomes (`P/outcomes.db`, `P/search.db`, `P/verdicts.json`, `P/shortcuts.json`, `P/topics.jsonl`, `candidates.jsonl`) | `outcomes.py` (`OUTCOMES_DB_NAME` 27, persona store 139–148), `shortcuts.py` (40), `falsify.py` (37), `shift.py` (199–234) | **Local**; a confirmed result reaches the memory backend only through an explicit later `memory add`/`user add` | All are derived or raw-index stores over machine-local `opencode.db`; verdict and tool evidence is machine-local by nature (A01: never sync to LiteLLM). There is no automatic compact-record path: `shift.scan` only reinforces an existing record or stages a pending local candidate (`shift.py:199–234`), and `topics scan` fails closed in litellm mode (`autolearn.py:1018–1021`, `2813–2814`). A preference that is later confirmed manually becomes central through the ordinary explicit add command, not as a side effect. | None for the indexes; a confirmed preference needs no separate migration because the explicit add is itself the migration. | Raw sightings and tool traces are private; only compact learning entered explicitly through `memory add`/`user add` goes central. | Local-only; index rebuilds are guarded against source moves; no automatic write can fail remotely. | None for storage; V2 schema compatibility of the indexes remains an A01-flagged verification item. |

## Implementation status (A07)

A07 adds no storage code and no speculative migration. The matrix above is the
outcome, not a backlog:

- **Already central (implemented in A04–A06, pinned by tests):** preferences,
  reinforcement and retention. They are ordinary registry records whose changed
  fields are covered by the existing `_MUTABLE` set
  (`litellm_memory.py:24–28`), so they need no new LiteLLM API.
- **Deliberately local (no lossless mapping, therefore not implemented):**
  behavioral rules (`written_to` absolute paths and `AGENTS.md` instruction
  authority), problem patterns and wiki renderings (no approved record type,
  direct reviewer edits), skill candidates (`proposals.json` with machine-local
  session IDs), curator data (redacted conversation excerpts and single-host
  runtime state), and decisions/outcomes (derived indexes over machine-local
  `opencode.db`, with promotion only through an explicit add command).
- **Deferred to A08 by contract:** the promoted `SKILL.md` is the only skill
  artifact that belongs in the Skills Hub; `skills.backend: litellm` still
  fails closed.

Implementing a local family now would either duplicate storage, invent a second
learning path, or depend on a LiteLLM API that is not verified in this package
(no semantic search is assumed). That is why there is no migration commit for
them.

## What deliberately stays local, and why

- **Machine coordination:** locks, gates, cooldowns, wrapper runtime, queue
  journals (per-mode), persona directory layout, installer state.
- **Privacy-bearing content:** observations, review Markdown, raw session
  indexes (`search.db`, `outcomes.db`), shift sightings before confirmation.
- **Rebuildable derivations:** wiki renderings, context view, SQLite indexes.
- **Authority-bearing instruction patches:** `AGENTS.md` edits; learned text must
  not become remote authority without an explicit approval step (A09/A11).
- **Pending taxonomy:** wiki patterns have no approved central record type; a
  lossy mapping is worse than no mapping.

## Where central storage would be lossy

- `rules.yaml`: `written_to` absolute paths are invalid on other machines; the
  lock and escalation counters assume a single host.
- Wiki patterns: no central record type represents their Markdown section
  structure (Trigger, Root cause, Resolution, Evidence, trailing `Updated:`),
  the line cap (`wiki.py:137–144`), consolidation tombstones, index and log
  provenance; direct reviewer edits (`references/reviewer.md:162–174`) bypass
  CLI helpers, so a silent mirror would drift.
- `proposals.json`: local session IDs cannot be validated centrally; verdict
  provenance stays with the local evidence.
- Observations/reviews: redacted excerpts would leave the E2EE regime
  (LiteLLM holds plaintext, see A06); no learning value justifies the move.
- `outcomes.db`/`search.db`: derived indexes over a machine-local source DB;
  a central copy would duplicate state that can be rebuilt and cannot be
  reconciled with another machine's source.

## The no-double-storage boundary (enforced and pinned)

In litellm mode the dispatch skips local store initialization for memory
families (`autolearn.py:2798–2824`), `refresh_context` writes only in local
mode (`autolearn.py:764–778`), and the legacy sync commands are blocked:
`cmd_sync_push` and `cmd_sync_pull` call `require_legacy_memory`
(`autolearn.py:740–743`, `2297–2299`, `2363–2365`). The inverse guard also
holds: when `AUTOLEARN_SYNC_API_KEY` is configured, `require_no_legacy_sync`
(`autolearn.py:735–738`) refuses litellm memory instead of letting both modes
write. The memory families therefore have exactly one authority: the backend,
with the offline queue as its single pending channel. Local knowledge families
keep working on local files in both modes, exactly as before. Pinned by
`test_litellm_memory.py::test_cli_uses_project_scope_without_local_initialization`,
`test_memory_operations.py::test_flat_registry_stays_available_after_queue_initialization`,
and the new `test_knowledge_scope.py` (memory-family commands never create or
write local registry stores; local-family commands never contact the backend).

## Failure behavior summary

- **Central categories** (preferences, reinforcement, retention): offline
  writes fail visibly (exit 1) and land in the persistent queue journal;
  `queue flush` replays them in order; identical retries are safe via
  deterministic keys and canonical readback; concurrent divergent writes
  surface as 409 conflicts, never silent last-write-wins.
- **Local categories**: unaffected by backend outages by construction — they
  never open a backend connection. In litellm mode the local-only commands
  (`topics scan`, `curator run`, `ui`) fail closed with
  "requires the local memory backend" instead of half-running.

## Preparation for A08 (Skills Hub)

Goes into the hub (A08 scope):

- The promoted `SKILL.md` body and frontmatter (`name`, `description`,
  `created_by: autolearn`, `created_at`, optional
  `verify: {command, expect_exit}`) — the compact, typed, human-approved
  artifact. The `verify:` block is the falsifiable claim A08/A09 can bind to;
  there is no separate `claims:` frontmatter field (`falsify.py:100–120`
  derives claims from `verify:` or the test suite).
- Archive/versions through the native hub endpoints; A03 already verified the
  transport details (`versioned=False`, offset pagination, and that the
  submissions endpoint's `has_more` must not be trusted — A08 must keep its
  own cursor).

Stays local (not hub material):

- `.usage.json` — machine-local usage/repair bookkeeping, including
  `promoted_from`; repair scans local discovery roots and rewrites usage
  locally.
- `PURPOSE.md` — persona-local provenance rendering.
- `proposals.json` — local session IDs and recurrence gating; only the
  promoted result is central.
- `verdicts.json` — falsification evidence and provenance; publication is
  gated by A09.
- Symlinks and install roots (`~/.agents/skills`) — machine-local install
  state; A10 owns the managed-install and sync policy.

Open A08 deployment decisions carried over from A01: connected DB, allowed
routes, managed-name policy, upload/deployment caps, private/disabled behavior
and role-separated provisioning. A08 now implements the adapter and fails
closed before local initialization when the storage key or base URL is missing;
see [A08 Skills Hub](skills-hub.md). None of the deployment decisions have been
confirmed against a running proxy.

## Open follow-ups

- **A08**: Skills Hub adapter; submission of promoted artifacts under the
  transport contract above. Implemented in `litellm_skills.py`; see
  [skills-hub.md](skills-hub.md).
- **A09**: approval service; no admin keys in the agent; revision/digest-bound
  checks.
- **A11**: learning continuity — implemented in
  [learning-lifecycle.md](learning-lifecycle.md): recurrence-gated skill
  creation in LiteLLM mode, the per-run skill cap, proposal-only `AGENTS.md`
  changes and the local decision audit record. Direct wiki/rule/Inspector write
  routing and curator reinforcement consumption in remote mode remain open;
  curator `run` stays local-only.
- **A14**: privacy budgets; raw conversation-derived content never goes
  central. Review/central payloads are byte-bounded, central memory writes are
  sanitized, audit files are local and 0600, and V2 state/ledger are excluded
  from encrypted sync; see [A14 efficiency and privacy](efficiency.md).
- **A11/A15**: `retention.py:165–187` still defines a module-level
  `registry_for` that builds a local `MemoryRegistry` for the `cmd_retention_*`
  helpers. The CLI does not use them (it wires `memory_registry()` at
  `autolearn.py:964–977`), but a direct import would bypass the backend.
  Remove or guard these helpers before they are reused.

Everything else in the A07 catalog is decided above and needs no further
package.
