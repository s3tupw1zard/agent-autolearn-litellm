# Isolated skills approver

This directory is a standalone approval service for autolearn Skills Hub
submissions. It is intentionally separate from the agent runtime: it does not
import `skills/autolearn`, it has no agent configuration, and it talks only to
the LiteLLM Skills Hub HTTP API.

The design, review catalog and deployment contract are in
[`docs/designs/litellm-integration/approver.md`](../docs/designs/litellm-integration/approver.md).

## What it does

`approver run` lists pending submissions, downloads each archive with its
quoted digest ETag, re-reads the submission immediately before deciding, and
binds the decision to that exact revision. A submission is approved only when
it is an allowlisted autolearn skill with a valid `SKILL.md`, a safe archive
layout, and no secrets, executable or binary content, policy changes, or
prompt-injection instructions. Everything else is rejected or held with a
stable reason code. Rejected updates never overwrite the last good skill.

## Commands

```bash
python -m approver check-config
python -m approver run --dry-run
python -m approver run
python -m approver review-archive /path/to/skill.zip --name example-skill
python -m approver restore --skill example-skill --version-id VERSION \
  --expected-skill-id SKILL_ID --expected-updated-at TIMESTAMP
```

`review-archive` is fully offline and needs no credentials. `restore` is an
admin-only operation and is limited to skills in the allowlist.

## Configuration

Only placeholders are shown here. Supply real values through the environment
or your secret manager, never in this repository.

| Variable | Default | Meaning |
| --- | --- | --- |
| `APPROVER_LITELLM_BASE_URL` | required | Proxy origin, HTTPS or loopback HTTP |
| `APPROVER_LITELLM_ADMIN_KEY_REF` | `env:APPROVER_LITELLM_ADMIN_KEY` | Secret reference for the dedicated admin key |
| `APPROVER_LITELLM_SUBMITTER_KEY_REF` | `env:APPROVER_LITELLM_SUBMITTER_KEY` | Secret reference for the autolearn submitter key |
| `APPROVER_ALLOWLIST_FILE` | `approver/allowlist.txt` | Read-only managed-skill allowlist |
| `APPROVER_STATE_FILE` | `./approver-state.json` | Idempotency state, written atomically |
| `APPROVER_LOG_FILE` | stderr | Optional audit log path |
| `APPROVER_MAX_CONCURRENCY` | `4` | Bounded worker count (1-16) |
| `APPROVER_DRY_RUN` | `false` | Review without mutating submissions |
| `APPROVER_EXPECTED_SUBMITTER` | unset | Optional exact submitter identity check |
| `APPROVER_LLM_ENABLED` | `false` | Reserved for a supplementary advisor |

The admin key is used only for `approve`, `reject` and `restore`; list,
detail and archive reads use the submitter key. The service rejects an admin
reference in the agent's `AUTOLEARN_*` namespace and refuses identical admin
and submitter credentials. Values are never logged or written to state.

## Tests

The tests are synthetic and use a local fake hub; they make no live calls.

```bash
uv run --no-project --with pytest pytest -q approver
```

## Container

```bash
docker build -t autolearn-approver approver
docker run --rm --read-only \
  -v approver-state:/var/lib/approver \
  -e APPROVER_LITELLM_BASE_URL=https://litellm.example.invalid \
  -e APPROVER_LITELLM_ADMIN_KEY -e APPROVER_LITELLM_SUBMITTER_KEY \
  autolearn-approver run
```

Mount the allowlist read-only and provide credentials through the platform's
secret mechanism. The image contains no secrets and runs as a non-root user.
