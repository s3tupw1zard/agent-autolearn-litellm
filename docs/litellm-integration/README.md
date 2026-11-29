# Autolearn with an optional LiteLLM backend

Autolearn stores everything locally by default. This directory documents the
optional central mode, where memory, skills and an advisory decision model are
served by a LiteLLM proxy that you operate yourself. Local mode keeps working
unchanged and remains the default for every installation.

> **Status of every statement here.** The wire contracts, limits and failure
> behavior were read from the pinned LiteLLM v1.111.0 source tree
> (`e3370c9d6152cc4407a55e06c101e3c7dd4168ab`) and are exercised by synthetic
> tests only. Nothing in this documentation has been verified against a running
> LiteLLM deployment, a real database, a real rate limiter or a production
> account. Treat the deployment facts as open until you confirm them on your own
> staging instance. The full list of unverified items is in
> [the test matrix](../designs/litellm-integration/test-matrix.md) and in
> [Staging and live verification](staging.md).

## What the integration changes

|Concern|Local default|Optional central mode|
|---|---|---|
|Agent memory|`memories.jsonl` per persona|LiteLLM `/v1/memory` records and immutable events|
|Session recall|local Markdown context|bounded, sanitized snapshot composed from remote records|
|Skills|persona skill tree and `SKILL.md`|LiteLLM Skills Hub submissions and published archives|
|Skill installation|local files|authorized `skill sync` from the hub|
|Approval|none needed|isolated approver service with an administrator key|
|Review decisions|deterministic|deterministic, optionally advised by a LiteLLM model alias|

The learning loop itself, the reviewer thresholds and the rule that a single
review changes at most one skill stay in force. A remote backend never grants a
new permission to the agent: the approver is a separate service with its own
privileged identity, and the agent's keys cannot publish, approve or delete
skills.

## Start here

1. [Installation](installation.md) – prerequisites, installer behavior and
   verification.
2. [Configuration](configuration.md) – the `litellm.yaml` example with
   placeholders, precedence and validation.
3. [Roles and keys](permissions.md) – separate storage, inference and approver
   administrator identities.
4. [Backends](backends.md) – what runs locally, what can run centrally and how
   the two combine.
5. [Migration and offline writes](migration.md) – import, export, the write
   journal and the cutover checklist.
6. [Security model](security.md) – untrusted data, scope, sanitizing, secret
   handling and the local-only files excluded from encrypted sync.
7. [Approver deployment](approver-deployment.md) – allowlist, review catalog,
   hard exclusions, revision binding and the container.
8. [Costs and token budgets](costs.md) – what consumes tokens and the
   conservative starting limits.
9. [Troubleshooting](troubleshooting.md) – symptoms, causes and actions.
10. [Supported harness versions](supported-versions.md) – OpenCode v1, OpenCode
    v2 and pi, and what is actually verified for each.
11. [Staging and live verification](staging.md) – the opt-in gate for live
    contract checks and the decision that has to be made before enabling it.

The design record, written while the integration was implemented, is kept
separately and is not duplicated here:

- [Design overview and persistence inventory](../designs/litellm-integration/README.md)
- [Pinned API contracts](../designs/litellm-integration/contracts.md)
- [Configuration details](../designs/litellm-integration/configuration.md),
  [transport](../designs/litellm-integration/transport.md),
  [memory](../designs/litellm-integration/memory.md),
  [recall](../designs/litellm-integration/recall.md),
  [migration](../designs/litellm-integration/migration.md),
  [knowledge scope](../designs/litellm-integration/knowledge-scope.md),
  [Skills Hub](../designs/litellm-integration/skills-hub.md),
  [approver](../designs/litellm-integration/approver.md),
  [skill sync](../designs/litellm-integration/skill-sync.md),
  [learning lifecycle](../designs/litellm-integration/learning-lifecycle.md),
  [decisions](../designs/litellm-integration/decisions.md),
  [V2 lifecycle](../designs/litellm-integration/v2-lifecycle.md),
  [efficiency](../designs/litellm-integration/efficiency.md)
- [Requirement-to-test matrix](../designs/litellm-integration/test-matrix.md)

## Quick start (placeholders)

```bash
# 1. Install the harness integration (local mode, nothing remote yet).
git clone <repository-url> agent-autolearn
cd agent-autolearn
bash install.sh

# 2. Describe your proxy and key references; store no secrets in YAML.
cp docs/litellm-integration/litellm.example.yaml \
   "${AUTOLEARN_HOME:-$HOME/.autolearn}/litellm.yaml"
#    edit base_url, identity labels and key reference names

# 3. Provide the two least-privilege keys in the environment that runs
#    autolearn; see permissions.md.
export AUTOLEARN_LITELLM_STORAGE_KEY='<storage-key>'
export AUTOLEARN_LITELLM_MODEL_KEY='<inference-key>'

# 4. Check that both sides agree before importing anything.
uv run skills/autolearn/scripts/autolearn.py memory status
uv run skills/autolearn/scripts/autolearn.py memory import --dry-run

# 5. Install the approver separately, with its own administrator key.
```

Do not flip `memory.backend` or `skills.backend` to `litellm` until steps 3–4
succeed and the deployment gates in
[permissions.md](permissions.md#deployment-gates) are confirmed. A selected
remote backend fails closed; it never silently falls back to local files.

## Explicitly out of scope

- Semantic or vector search. The memory CRUD API has no embedding or
  full-text search, and the integration does not add a vector store.
- Automatic skill publication. Every uploaded skill is a submission that an
  administrator must approve.
- Anthropic's `/v1/skills` route. Only the native `/skill-hub/*` API is used.
- End-to-end encryption for central mode. Encrypted legacy sync and the
  LiteLLM backend are alternatives; the proxy and its database see plaintext.
- Multi-tenant administration, per-team approval roles or delegated grants.
  Those remain deployment responsibilities outside this repository.
