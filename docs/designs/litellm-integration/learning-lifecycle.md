# A11: learning continuity in LiteLLM mode

A11 keeps the existing observer → reviewer → curator learning loop and makes it
safe when LiteLLM supplies memory or skills. It does not add a second learning
engine. Local mode remains the default and keeps its current behavior; LiteLLM
mode tightens only the points where remote writes or unbounded skill creation
would otherwise leak authority.

The scope decisions are in [knowledge-scope.md](knowledge-scope.md). Remote
memory and skills contracts are in [memory.md](memory.md),
[skills-hub.md](skills-hub.md), and [skill-sync.md](skill-sync.md).

## What stays where

| Learning function | Local mode (default) | LiteLLM mode |
|---|---|---|
| Observer / reviewer / curator prompts and references | Unchanged | Unchanged; same prompts and steps |
| Corrections, reinforcement, relevance and retention | `registry.py` + `retention.py` local JSONL | Memory family through `/v1/memory`; reinforcement and retention fields stay in metadata. No local copy |
| Wiki patterns, renderings, ledgers, `PURPOSE.md` | Local files | Local files; compact wiki-derived records are not auto-centralized |
| Proposals, verdicts, outcomes, shortcuts, session index | Local JSONL/SQLite | Local; they are raw/derived evidence, not central memory |
| Curator `run` | Local lifecycle mutations | Fails closed with `requires the local memory backend`; `curator status` still reads local state |
| Skill create / patch / archive / list | Local `SKILL.md`, usage, symlink | Skills Hub adapter; member uploads go to `pending_review`, admin approval stays outside the agent |
| AGENTS.md escalation | `improve.py escalate --apply` writes the scoped file | Proposal only; the file is never written by the tool |
| Memory-vs-skill decision record | Not written (behavior unchanged) | Appended locally to `P/learning-decisions.jsonl` |

Curator `run` staying local is deliberate: A07 made it local-only, and its
pruning, falsification, wiki consolidation and usage repair all operate on the
local skill tree. Making it remote would require a second lifecycle writer and
is left open. Skill lifecycle mutations are still available in LiteLLM mode via
`skill patch`, `skill archive` and `skill list`.

## Thresholds and budgets

| Gate | Value | Enforced by |
|---|---|---|
| Recurrence before a new skill | 3 distinct sessions (`proposer_min_sessions`) | `proposer.is_recurrent` / `proposer.scan`; `skill create` in LiteLLM skills mode |
| Auto-promotion after falsification | proposal `verified: true` | `promote_proposals` |
| Skills created per review | 1 (reviewer hard gate) | `references/reviewer.md` Step 7 |
| Skills created per promotion run | `budgets.max_skill_changes_per_review`, default 1, allowed 0–1 | `promote_proposals` in LiteLLM skills mode only |
| Review trigger | 5 turns local / 10 turns LiteLLM (`budgets.review_threshold`) | Plugin/reviewer trigger; legacy flat config values still win |
| Reviews per day | 60 local / 20 LiteLLM (`budgets.max_reviews_per_day`) | JS throttle from review files; global in both modes |
| Reviews per location per day | off local / 10 LiteLLM (`budgets.max_reviews_per_day_per_project`) | JS throttle from the local review ledger (UTC day) |
| Parallel reviews | off local / 1 LiteLLM (`budgets.max_concurrent_reviews`) | Atomic slot directory before spawn |
| Review prompt size | 6000 tokens ≈ 24 KB (`budgets.max_review_tokens`) | UTF-8 byte ceiling; oldest turns dropped first |
| Central memory record | 1500 tokens ≈ 6 KB (`budgets.max_record_tokens`) | UTF-8 byte ceiling before `/v1/memory`; oversized input rejected |

The two “one skill” limits are different. The reviewer gate limits an agent
review; the promotion cap limits a single `proposals scan` / curator-style run,
which can otherwise promote every verified proposal at once. Local mode keeps
its uncapped promotion behavior.

## Memory versus skill

The decision is deterministic and needs no model call:

- **Patch** when an existing skill covers the pattern. Patching an existing
  skill is preferred over creating another one and is not recurrence-gated.
- **Skill** when the pattern appears in at least the recurrence threshold of
  distinct sessions and its resolution has passed verification (for promoted
  proposals) or the reviewer supplied matching evidence.
- **Memory** otherwise. A one-off pattern goes to the explicit `memory add`
  path, or to a wiki pattern page when it is durable project knowledge. It does
  not become a skill.

In LiteLLM skills mode, `skill create` requires
`--recurrence-evidence "<request terms>"`. The evidence is checked against the
local session index with `proposer.is_recurrent`; a non-recurrent pattern is
refused with a message that points to `memory add` or a wiki pattern. Local mode
ignores the flag and keeps its previous behavior.

When the check runs in LiteLLM mode, one JSON line is appended to
`P/learning-decisions.jsonl` with `recorded_at`, `signal`, `sessions_count`,
`threshold`, `benefit`, `decision`, `rationale`, `mode`, `source` and the
candidate `skill` name. This is an audit trail only: nothing reads it back, and
it never drives learning. The file lives in the persona directory, like
`proposals.json`, because session context and tool evidence stay local.

## AGENTS.md policy

Behavioral rules remain in `~/.agent-improvement/rules.yaml`. `improve.py`
counts observations and decides when a rule is due for a scoped `AGENTS.md`.
In local mode `escalate --apply` writes the file exactly as before.

In LiteLLM mode (`memory.backend` or `skills.backend` is `litellm`),
`escalate --apply` never calls the write helper. It prints the suggested
addition, records `escalation`, `escalated_at` and `proposal_only: true` in
`rules.yaml`, and tells the user to apply the rule themselves. `confirm` still
records a human-written rule and clears `proposal_only`. If the mode cannot be
determined because the configuration is invalid, the command fails closed
instead of assuming local write permission.

This is proposal-only, not a second store: `rules.yaml` is the existing rule
store and the existing escalation status is the proposal record.

## Failure behavior

- A selected remote backend never falls back to local storage. An unconfigured
  or credential-less LiteLLM memory/skills backend raises a configuration error
  before local persona stores are initialized.
- Offline writes fail visibly; the memory queue journals only prepared,
  idempotent writes and replay stays explicit (`queue flush`). Learning code
  never silently writes a local registry in place of a failed remote call.
- Recall keeps A05 behavior: `litellm.offline: fail` reports the failed read and
  injects nothing; `read_cache` may use an expired matching snapshot only for
  connection/timeout/429/5xx, never for auth, authz, schema or pagination
  errors, and never as a local registry fallback.
- A refused one-off skill creation exits non-zero after recording the `memory`
  decision. It creates no skill and no local skill file.
- A malformed or unreadable configuration makes the AGENTS.md mode check exit
  non-zero rather than writing locally.

## What A11 deliberately leaves open

- Direct wiki, rule and Inspector writes still bypass the memory backend until
  an approved pattern record type exists. They remain local agent writes.
- Curator reinforcement consumption in remote mode is not implemented; curator
  `run` remains local-only.
- `retention.py:165–187` still defines `registry_for` helpers that construct a
  local `MemoryRegistry`; the CLI does not use them, but they must be removed or
  guarded before reuse (A11/A15 risk in `knowledge-scope.md`).
- The `learning-decisions.jsonl` file is local audit only. Moving it to central
  memory would need a typed record and a new contract.

## A12 handoff

A12 (Decisions) can optionally consume the decision record, but must not make
it authoritative. Safe integration points are:

- adding an advisory `benefit` estimate or classification to a decision record;
- explaining a `memory` vs `skill` choice to the user;
- ranking candidates for review.

A classifier result must never authorize a memory write, a skill creation, an
AGENTS.md write or a publication. The deterministic recurrence evidence above
stays the gate; A12 needs a verified alias, cost policy and restricted route
before any call is added.
