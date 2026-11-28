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
  the legacy encrypted sync is blocked while litellm is selected.

## Decision matrix

| Category | Source today | Target in litellm mode | Rationale | Migration | Privacy / scope | Failure behavior | Follow-ups |
|---|---|---|---|---|---|---|---|
| Preferences (user profile, `type=user`) | `P/memories.jsonl` rows, CLI `user add/remove/list` (`autolearn.py:1042–1064`) | **Central: memory backend** (implemented A04–A06) | Already typed registry records; the backend models them losslessly with the existing fields and owner checks. | A06 `memory import` routes unlabeled `type=user` rows to the global lane; canonical readback makes retries safe. | Scope `user`: own `user_id` namespace, global lane. Scope `team`: same-team reads, only the owner writes; recall shows global `type=user` rows only to their owner. | Offline: exit 1 plus persistent queue journal, replayed via `queue flush`; permanent rejections (401/403/409/422) are surfaced, never dropped. | None. |
| Reinforcement (`reinforcements`, `last_reinforced`) | Registry fields, CLI `strengthen`/`weaken` (`autolearn.py:908–949`), shift auto-reinforce | **Central: memory backend** (implemented) | Already registry fields; reinforce is a day-unique event, weaken is a causal field event, so parallel writers conflict visibly instead of losing updates. | Same import path as records; reinforcement history rides the record metadata. | Owner-only mutations in team scope; the event log preserves who reinforced when. | Offline: queued and replayed in order; a divergent concurrent write yields 409, deliberately not merged away. Auto-reinforce via `topics scan` is a local-only command and does not run in litellm mode. | A11 decides whether the curator consumes reinforcement in remote mode. |
| Retention (`retention_score`, `tier`, `scored_at`, `status`, `evicted_at`) | `retention.py` scoring writes through the registry | **Central: memory backend** (implemented) | All retention fields are `_MUTABLE` record fields, so scoring and eviction are ordinary causal merge events; eviction is a status change, not a deletion. | Score fields import with the record; no separate migration. | Same record scope as the owning memory; team scope: owner-only writes. | Offline: queued; scoring is re-runnable and idempotent per field. Hard deletes happen only through explicit `memory remove`, never through retention. | None. |
| Behavioral rules (`~/.agent-improvement/rules.yaml`, `AGENTS.md`) | `improve.py` observe/escalate/confirm, `AGENTS.md` patching | **Local** | Rule records embed machine-local absolute `written_to` paths and lock state; `AGENTS.md` patches carry instruction authority. Centralizing would replicate stale paths and silently grant learned text authority on other machines. A01 already requires: text learned as data must not acquire authority. | None; rules are per-machine by design. | Rules may reference local conversations; a central copy would leak machine layout and instruction authority. | Never remote, so no remote failure mode; the store keeps its own `FileLock`. | A11: route remote-mode rule effects as proposals only. |
| Problem patterns (wiki `patterns/*.md`, `index.md`) | `wiki.py` write/update, reviewer may edit directly | **Local** (taxonomy pending) | The memory record schema has no pattern record type: structured pattern frontmatter, line caps, consolidation tombstones and index/log provenance have no lossless central representation. Mapping a pattern body into a memory `text` row would drop that structure. | None until a pattern record type is designed and approved. | Patterns summarize observed behavior; review-level excerpts are already redacted locally. | Never remote in this package; the wiki keeps its local atomic writes. | A11 must first route direct reviewer/curator wiki writes through an approved record type. |
| Wiki renderings and ledgers (`logs.md`, `skill-impact.md`, `context.md`, `consolidated/`) | `wiki.py` append/compose, curator consolidation | **Local** | Append-only evolution log, harness-only impact ledger and derived renderings; all are rebuildable from patterns plus the log. Centralizing derived views duplicates data without a conflict contract for append-only streams. | None; rebuild locally. | Renderings repeat pattern content at lower fidelity. | Never remote. | None (follows the patterns decision). |
| Skill candidates (`P/proposals.json`) | `proposer.py` scan/verify/confirm/dismiss, promotion in `autolearn.py` | **Local**; the *promoted result* goes to the **Skills Hub in A08** | Proposals embed local session IDs and verdict provenance that are meaningless centrally; the recurrence gate is local analytics. The promoted `SKILL.md` is the compact, typed, human-approved artifact, so it is the only centralizable piece. | None for the proposal file; promotion into the hub is A08 work with A09 approval. | Request summaries are conversation-derived; they stay local until promoted. | Never remote in this package; promotion failures are local. | A08 (hub submission), A09 (approval gate). |
| Curator data (`.curator_state.json`, `observations.jsonl`, `P/reviews/*.md`, locks/gates) | Plugin appends, reviewer CLI `log review-complete` (`autolearn.py:1892–1923`), curator state | **Local** | Runtime state (last-run, cooldowns, wrapper gates, locks) is single-host coordination. Observations and reviews contain redacted conversation excerpts, and A06's security model already notes LiteLLM holds plaintext; centralizing them would move private content out of the encrypted-sync regime for no learning gain. | None; `curator run`, `topics scan` and `ui` are local-only commands and fail closed in litellm mode. | Redacted excerpts are the most privacy-sensitive family in the catalog. | Local-only by construction; the curator never contacts the backend. | A14 owns privacy budgets; A11 owns routing if a compact approved subset is ever promoted. |
| Decisions/outcomes (`P/outcomes.db`, `P/search.db`, `P/verdicts.json`, `P/shortcuts.json`, `P/topics.jsonl`, `candidates.jsonl`) | `outcomes.py`, `shortcuts.py`, `falsify.py`, `shift.py` | **Local**; confirmed compact results already flow into the memory backend as ordinary records | All are derived or raw-index stores over machine-local `opencode.db`; they are rebuildable, and verdict/tool evidence is machine-local by nature (A01: never sync to LiteLLM). Confirmed topic sightings become `type=user`/`memory` records through the normal add path, which *is* central. | None for the indexes; confirmed preferences need no separate migration because they are registry records. | Raw sightings and tool traces are private; only compact confirmed learning goes central. | Local-only; index rebuilds are guarded against source moves. | None for storage; V2 schema compatibility of the indexes remains an A01-flagged verification item. |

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
- Wiki patterns: no central record type represents frontmatter, line caps,
  consolidation tombstones, index and log provenance; direct reviewer edits
  bypass CLI helpers, so a silent mirror would drift.
- `proposals.json`: local session IDs cannot be validated centrally; verdict
  provenance stays with the local evidence.
- Observations/reviews: redacted excerpts would leave the E2EE regime
  (LiteLLM holds plaintext, see A06); no learning value justifies the move.
- `outcomes.db`/`search.db`: derived indexes over a machine-local source DB;
  a central copy would duplicate state that can be rebuilt and cannot be
  reconciled with another machine's source.

## The no-double-storage boundary (enforced and pinned)

In litellm mode the dispatch skips local store initialization for memory
families (`autolearn.py:2798–2823`), `refresh_context` writes only in local
mode, and `require_no_legacy_sync` blocks the legacy encrypted sync while
litellm is selected. The memory families therefore have exactly one authority:
the backend, with the offline queue as its single pending channel. Local
knowledge families keep working on local files in both modes, exactly as
before. Pinned by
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

- The promoted `SKILL.md` body and frontmatter (name, description, claims,
  usage) — the compact, typed, human-approved artifact.
- Archive/versions through the native hub endpoints; A03 already verified the
  transport details (`versioned=False`, offset pagination, and that the
  submissions endpoint's `has_more` must not be trusted — A08 must keep its
  own cursor).

Stays local (not hub material):

- `.usage.json` — machine-local usage/repair bookkeeping; repair scans local
  discovery roots and rewrites usage locally.
- `PURPOSE.md` — persona-local provenance rendering.
- `proposals.json` — local session IDs and recurrence gating; only the
  promoted result is central.
- `verdicts.json` — falsification evidence and provenance; publication is
  gated by A09.
- Symlinks and install roots (`~/.agents/skills`) — machine-local install
  state; A10 owns the managed-install and sync policy.

Open A08 decisions carried over from A01: connected DB, allowed routes,
managed-name policy, upload/deployment caps, private/disabled behavior and
role-separated provisioning. No Skills Hub code exists yet; `skills.backend:
litellm` fails closed with "skills LiteLLM backend is not available yet"
until A08 ships.

## Open follow-ups

- **A08**: Skills Hub adapter; submission of promoted artifacts under the
  transport contract above.
- **A09**: approval service; no admin keys in the agent; revision/digest-bound
  checks.
- **A11**: learning continuity — routing direct wiki/rule/Inspector writes
  once an approved pattern record type exists; `AGENTS.md` as proposal-only in
  remote mode; curator reinforcement consumption in remote mode.
- **A14**: privacy budgets; raw conversation-derived content never goes
  central.

Everything else in the A07 catalog is decided above and needs no further
package.
