# Upstream preparation: six ordered pull requests (A16)

This document splits the LiteLLM integration that was developed on
`feature/litellm-integration` into six reviewable pull requests, without
rewriting history and without pushing anything. It records the branch layout,
the commits and files per branch, the dependencies, the gate result for every
branch, and ready-to-use PR titles and descriptions.

Nothing here is pushed. Every branch exists only in the local clone.

## Layout

- Base: `main` at `0b3218143c01ef61e0431d2a47d01bba97b515ad`.
- Integration branch: `feature/litellm-integration`, unchanged and still
  reachable. It contains the full 60-commit series plus the A16 documentation.
- The six proposal branches are **stacked**: each one starts at the tip of the
  previous branch and adds one contiguous commit group. Every branch is
  therefore a state that was built and tested as a whole.
- The branch tips are the original commit IDs. Nothing was squashed,
  reordered or rewritten, so branches 1–5 are byte-identical to the reviewed
  history. Branch 6 starts at `5fc33d3` and adds the A16 documentation commits,
  cherry-picked so that its tree equals the integration branch.

Why stacked rather than six branches from `main`: the groups genuinely depend
on each other. The memory backend uses the transport added in group 1, the
approver verifies submissions through the Skills Hub client from group 3, and
the V2 plugin work consumes the recall contract from group 2. Six branches from
`main` would require artificial file surgery, and the resulting combinations
were never tested. Stacked PRs keep every intermediate state runnable and let
reviewers read one diff at a time.

|PR|Branch|Tip|Commits|Depends on|Gate|Standalone PR|
|---|---|---|---|---|---|---|
|1|`litellm/01-storage-config-transport`|`7b552db`|8|`main`|237 passed, 6 Bun errors|yes|
|2|`litellm/02-memory-recall-migration`|`2ee0afb`|13|PR 1|286 passed, 6 Bun errors|no|
|3|`litellm/03-skills-hub`|`99cb495`|3|PR 1|329 passed, 6 Bun errors|no|
|4|`litellm/04-approver-skill-sync`|`6050ca0`|16|PR 3 (and PR 1)|375 passed, 84 approver|no|
|5|`litellm/05-decisions`|`9b6a02a`|6|PR 1, PR 2|420 passed, 84 approver|no|
|6|`litellm/06-v2-efficiency-tests-docs`|`5fc33d3` + the A16 docs commits|14 + docs|PR 2, PR 3/4, PR 5|446 passed, 3 skipped, 84 approver, 60/5/23 Node|no|

"Standalone PR" answers whether the branch can be merged into `main` on its
own without its stack. Only PR 1 can. The others are reviewable independently
but merge in order.

## PR 1 — configuration, storage interfaces and transport

Branch `litellm/01-storage-config-transport`, base `main`.

Commits:

- `e63750a` docs(design): inventory persistence and verify LiteLLM contracts for integration
- `dc94b32` docs(design): record reproducible test baseline
- `6d23d79` feat(config): define validated LiteLLM integration settings
- `072935c` fix(config): preserve legacy budget reader behavior
- `726b981` feat(storage): add independent local memory and skills backends
- `9b31d68` feat(config): declare immutable learning event strategy
- `10ca011` feat(transport): add shared LiteLLM storage client
- `7b552db` docs(design): document LiteLLM transport contract

Files: `docs/designs/litellm-integration/{README,contracts,configuration,transport}.md`,
`skills/autolearn/scripts/{config,storage,litellm_transport}.py` and their tests,
plus the call-site refactor in `autolearn.py`, `composer.py`, `retention.py` and
`shift.py`.

Dependency: none. This is the only mergeable unit on its own.

PR title: **config: add validated LiteLLM settings and local storage interfaces**

PR body:

> Adds one typed, fail-closed configuration document
> (`$AUTOLEARN_HOME/litellm.yaml`) and independent memory/skills storage
> interfaces. Local behavior and the existing flat persona keys stay
> unchanged; unknown or duplicate keys are rejected instead of ignored.
> Also adds the shared HTTP transport used by later changes: HTTPS origin
> validation, no redirects, bounded retries with one per-request deadline,
> redacted logging and offset/page iterators.
>
> Verified: `pytest -q skills/autolearn/scripts` (config, storage, transport
> suites). No network calls are made by the tests.

## PR 2 — central memory, recall and migration

Branch `litellm/02-memory-recall-migration`, stacked on PR 1.

Commits:

- `c55e06a` feat(memory): add scoped LiteLLM memory backend
- `b7b7a9e` docs(design): document LiteLLM memory contract
- `a77762e` feat(memory): compose bounded LiteLLM recall snapshots
- `86f63ac` feat(plugin): inject scoped recall through OpenCode v2 context
- `f382dff` docs(memory): describe recall budgets and cutover requirements
- `15f926f` feat(memory): add bounded offline write journal
- `5f53ccf` feat(memory): queue temporary LiteLLM writes for verified replay
- `f0e6e03` feat(memory): import and export registries between backends
- `c704275` docs(designs): document memory migration and offline operations
- `87ddfdf` docs(designs): define knowledge scope for central storage
- `9bc6ac6` test(knowledge-scope): pin remote-only memory writes and local families
- `a80fd6c` docs(designs): correct knowledge scope claims
- `2ee0afb` test(knowledge-scope): assert causal events instead of trivially empty base rows

Files: `litellm_memory.py`, `recall.py`, `recall_cache.py`, `memory_queue.py`,
`memory_migration.py`, tests, plugin recall injection and `install.sh` backend
detection.

Dependency: PR 1 (transport, storage interfaces, config).

PR title: **memory: add scoped LiteLLM storage, bounded recall and offline migration**

PR body:

> Implements the LiteLLM memory backend behind the storage interface:
> deterministic per-record keys, immutable events, scoped reads, canonical
> readback after a conflict, bounded paging and no local fallback. Adds
> bounded recall composition for the OpenCode v2 context hook, a local
> bounded write journal for transient failures, and explicit import/export
> commands. Recall is fenced and labelled as untrusted; the Inspector and topic
> scanner remain local-only.
>
> Verified: memory, recall, queue, migration and knowledge-scope suites, plus
> the Node recall tests. The remote contract is source-pinned to LiteLLM
> v1.111.0; no live deployment was used.

## PR 3 — Skills Hub backend and deterministic archives

Branch `litellm/03-skills-hub`, stacked on PR 1.

Commits:

- `61bc5a4` feat(skills): add deterministic SKILL.md archive format
- `b80156f` feat(skills): add LiteLLM Skills Hub backend
- `99cb495` docs(skills): document the LiteLLM Skills Hub contract

Files: `skill_manifest.py`, `litellm_skills.py`, tests, `storage.py` and
`autolearn.py` routing.

Dependency: PR 1 (transport, storage, config). The hub client needs no memory
module.

PR title: **skills: add the Skills Hub backend and deterministic skill archives**

PR body:

> Adds a deterministic SKILL.md ZIP format and a client for the native
> `/skill-hub/*` API: list, detail, upload, revision-bound submission edits,
> archive download with digest verification and version listing. Uploads are
> submissions; publication remains an administrator action. Client-side
> validation mirrors the documented archive limits and rejects unsafe member
> paths, encryption and duplicate names.
>
> Verified: skill manifest and Skills Hub suites. Anthropic's `/v1/skills`
> route is intentionally out of scope.

## PR 4 — approver service, authorized skill sync and lifecycle

Branch `litellm/04-approver-skill-sync`, stacked on PR 3.

Commits:

- `3288397` feat(approver): add isolated skills approval service
- `84d823b` test(approver): cover the review catalog and approval workflow
- `aac8841` docs(approver): document operation, roles and the review catalog
- `965e585` fix(approver): verify approvals through the submitter identity
- `4ee634f` test(approver): cover submitter-side approval verification
- `01e0e15` docs(approver): describe submitter-side approval verification
- `8eccc5c` fix(approver): refuse to approve colliding published skills
- `df152c4` test(approver): cover published-skill collisions
- `6679088` docs(approver): document published-skill collision findings
- `e0f2259` test(approver): measure review concurrency independently of HTTP timing
- `bb54aea` feat(skills): add authorized skill synchronization for LiteLLM mode
- `4672c22` test(skills): cover sync updates, rollback and ownership boundaries
- `4c46694` docs(litellm): specify A10 skill sync and V2 reload behavior
- `83f93d3` feat(learning): gate skills on recurrence in LiteLLM mode
- `441b80a` test(learning): cover lifecycle policy in local and LiteLLM modes
- `6050ca0` docs(litellm): specify A11 learning lifecycle and policy

Files: the whole `approver/` package, `skill_sync.py` and its test,
`learning_policy.py`, CLI wiring, `skills/autolearn/SKILL.md` and references,
design docs `approver.md`, `skill-sync.md`, `learning-lifecycle.md`.

Dependency: PR 3 (hub contract) and PR 1 (transport/config). It does not need
PR 2, but the integration branch order keeps memory before skills; a reviewer
could in principle take 1 → 3 → 4 and add 2 later.

PR title: **approver: add an isolated skill approval service, authorized sync and lifecycle gating**

PR body:

> Adds a standalone, stdlib-only approval service that binds every decision to
> the reviewed revision and a submitter identity, enforces a read-only
> allowlist, rejects policy paths and executable content, and never executes a
> skill's `verify` command. Adds explicit, allowlisted `skill sync` with atomic
> swaps and last-good recovery, plus the LiteLLM-mode learning policy:
> recurrence evidence before a new skill, one skill change per review, local
> audit, and AGENTS.md as a proposal rather than a write.
>
> Verified: 84 approver tests against a fake hub, plus sync and lifecycle
> suites. Admin and submitter keys are separate; deployment gates are
> documented but unverified.

## PR 5 — optional advisory decisions

Branch `litellm/05-decisions`, stacked on PR 2.

Commits:

- `a2afbe8` feat(config): add opt-in decisions settings
- `955f35b` feat(decisions): add validated optional decisions client
- `5f84ff9` feat(learning): attach optional decisions advisory
- `ea2674d` test(decisions): cover validated client and deterministic fallback
- `a59cf39` docs(decisions): specify optional decisions and A13 handoff
- `9b6a02a` test(decisions): use a synthetic model alias

Files: `litellm_decisions.py`, config and transport touch-ups, learning
integration, tests, design doc `decisions.md`.

Dependency: PR 2 (learning integration and budgets) and PR 1. Disabled by
default; no model alias is hardcoded.

PR title: **decisions: add an opt-in, advisory model client**

PR body:

> Adds an optional client for `/v1/decisions` and `/v1/systemone` with strict
> request and response validation, a byte-bounded context, a persisted daily
> call budget and typed refusals. Answers are recorded as advisory input and
> never change the deterministic review decision. Off by default; when off, no
> model call is made and no new dependency is required.
>
> Verified: 19 client tests and 8 integration tests with a synthetic alias.

## PR 6 — V2 lifecycle, efficiency limits, tests and operator docs

Branch `litellm/06-v2-efficiency-tests-docs`, stacked on PR 5. It also carries
the A16 documentation commits, so its tree matches the integration branch.

Commits:

- `2d898e0` feat(v2): resolve session lifecycle and dedupe reviews per section
- `fa94c4f` test(v2): cover lifecycle, dedupe and restart behavior
- `7abe865` docs(v2): record verified OpenCode 2.4.2 lifecycle facts
- `366bfd3` feat(privacy): bound central payloads and add request deadlines
- `87b18cb` feat(plugin): enforce configured budgets, slots and bounded reviews
- `21f0ee9` test(efficiency): cover budgets, deadlines, slots and privacy boundaries
- `b2726ec` docs(efficiency): document A14 limits, deadlines and privacy matrix
- `b71ce10` test(transport): assert platform trust, ALPN and no keylog or pinning
- `ffa93e7` test(memory): score and evict retention through immutable remote events
- `ca9f024` test(skills): bound unpacked archives and reject unsafe member paths
- `777de04` test(skills): cover revision-bound submission edits, pagination guards and archive ETags
- `f10167f` test(v2): forget buffered lifecycle state when a session is deleted
- `02bfc32` test(live): gate optional staging contract checks behind a confirmed target
- `5fc33d3` docs(test): add the A15 requirement-to-test matrix and A16 handoff
- plus the A16 commits: the operator guide in `docs/litellm-integration/` and
  this plan

Files: `plugin/autolearn-v2-lifecycle.mjs`, plugin core and v2 wiring, V2 and
efficiency tests, `privacy.py`, design docs `v2-lifecycle.md`, `efficiency.md`,
`test-matrix.md`, `docs/litellm-integration/` and the README pointer.

Dependency: PR 2 (recall and budgets), PR 4 (lifecycle policy), PR 5 (decision
advisory). This is the integration capstone.

PR title: **v2: add lifecycle-aware reviews, enforced efficiency limits and the verification record**

PR body:

> Bundles the remaining cross-cutting work: OpenCode 2.4.2 session lifecycle
> handling (root-session review units, per-section dedupe, compaction and
> restart checkpoints), enforced review and recall budgets including parallel
> slots and a hashed review ledger, shared payload sanitizing, and the full
> requirement-to-test matrix with the opt-in staging gate. Adds the operator
> guide for deployment, roles, migration, security, costs, troubleshooting and
> supported harness versions.
>
> Verified: the complete gate — 446 passed, 3 skipped, 62 subtests, 6 known
> Bun-dependent sync E2E errors; 84 approver tests; 60/5/23 Node checks. No live
> deployment was used; the live-open list stays explicit.

## Merge order

`main` → 1 → 2 → 3 → 4 → 5 → 6. Branches 2 and 3 both build on 1 and could be
reviewed in parallel; 4 needs 3, 5 needs 2, and 6 needs all previous groups.
Merging out of order will produce conflicts in `autolearn.py`, `storage.py` and
`config.py`, which are shared call sites by design.

What upstream can take as its own PR: PR 1 alone, today. Any further split
would require re-testing an untested combination. If upstream asks for the
approver as a separate PR, it can be carved out of PR 4 after PR 3 because the
folder is self-contained, but that split is not prepared here.

## Gate per branch

The gate commands are the same as on the integration branch. Each branch was
checked out in a throwaway worktree, tested, and removed. `n/a` means the module
or test file does not exist at that revision, which is expected for a stacked
branch.

|PR|Python|Approver|Node|
|---|---|---|---|
|1|237 passed, 6 errors, 62 subtests|n/a, module absent|curator 40|
|2|286 passed, 6 errors, 62 subtests|n/a, module absent|curator 40, recall 4|
|3|329 passed, 6 errors, 62 subtests|n/a, module absent|curator 40, recall 4|
|4|375 passed, 6 errors, 62 subtests|84 passed|curator 40, recall 4|
|5|420 passed, 6 errors, 62 subtests|84 passed|curator 40, recall 4|
|6|446 passed, 3 skipped, 6 errors, 62 subtests|84 passed|curator 60, recall 5, lifecycle 23|

Branch 6 was gated at `5fc33d3`; the A16 documentation commits that follow it are text-only and do not change any test input.

The six errors are the legacy encrypted-sync E2E tests that need Bun and are
pre-existing on `main`; they are present on every branch and are not caused by
this series. The three skips appear only on branch 6, where the opt-in staging
module exists and no target is configured. No skipped or failed test is hidden:
branches 1–5 have no staging module, hence no skips.

## Open blockers

Deployment and live verification remain open for all six PRs; they are not
merge blockers for the code review but they block a production rollout:

- Provisioning of proxy, database, limiter, route grants and role-separated
  keys is unverified.
- The approver has never approved against a real hub; `expected_revision`
  behavior, publish and restore effects are source-pinned only.
- No live OpenCode v2 envelope was captured.
- The two-writer `409` race, TLS chain and deadline behavior under load need
  staging.
- Staging is not provisioned and A16 does not decide to enable the gate.

See `docs/litellm-integration/staging.md` and
`docs/designs/litellm-integration/test-matrix.md`.
