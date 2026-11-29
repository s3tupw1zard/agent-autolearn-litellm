# Approver deployment

The skills approval service is a separate process with a separate identity.
The agent can create submissions; it cannot approve or publish them. Running
the approver inside the agent's environment, with the agent's key, would defeat
the separation and is not supported.

## Why a separate service

LiteLLM v1.111.0 has no narrow, server-native "approver" role for ordinary
submissions, and it does not publish member uploads automatically. Approval and
publication are administrator actions. Holding an administrator key in the
agent process would give a compromised agent full control of the hub, so the
administrator key lives only in this service.

The approver is stdlib-only Python and does not import the autolearn skill
package. It talks to the hub over HTTP and keeps its own state file.

## Commands

```bash
python3 -m approver check-config         # validate configuration, then exit
python3 -m approver run --dry-run        # review without approving
python3 -m approver run --max-submissions 50 --concurrency 2 --json
python3 -m approver review-archive skill.zip --name example-skill  # offline; no key
python3 -m approver restore --skill example-skill --version-id <version-id> \
    --expected-skill-id <id> --expected-updated-at <timestamp>
```

Exit codes:

|Code|Meaning|
|---|---|
|`0`|Success; all reviewed submissions were handled or intentionally skipped|
|`1`|Configuration error|
|`2`|Contract or transport error|
|`3`|A submission was rejected by the catalog or archive policy|
|`4`|Partial run or network interruption; retry is safe|

`review-archive` reads a local ZIP and never calls the proxy, which makes it
useful for pre-flight checks on a build machine.

## Configuration

|Variable|Default|Purpose|
|---|---|---|
|`APPROVER_LITELLM_BASE_URL`|required|Proxy origin, HTTPS or loopback HTTP|
|`APPROVER_ADMIN_KEY_REF`|required|`env:NAME` for the administrator key|
|`APPROVER_SUBMITTER_KEY_REF`|required|`env:NAME` for a storage-role key used to verify the submitter identity|
|`APPROVER_ALLOWLIST_FILE`|`./allowlist.txt`|Read-only list of managed skill slugs|
|`APPROVER_STATE_FILE`|`./approver-state.json`|Atomic `0600` idempotency state|
|`APPROVER_LOG_FILE`|unset|Metadata-only log destination|
|`APPROVER_MAX_CONCURRENCY`|`4`|Parallel reviews, `1`–`16`|
|`APPROVER_PAGE_LIMIT`|`20`|Submission page size|
|`APPROVER_MAX_SUBMISSIONS`|`200`|Upper bound per run|
|`APPROVER_DRY_RUN`|`false`|Review only|
|`APPROVER_EXPECTED_SUBMITTER`|unset|Pin the expected submitter identity|
|`APPROVER_LLM_ENABLED`|`false`|Optional advisor; it can add findings, never approve|

The two key references must resolve to different values. The administrator
reference must not be in the `AUTOLEARN_*` namespace, so an agent environment
cannot supply it by accident.

## Allowlist

```
# One lowercase skill slug per line. Blank lines and '#' comments are ignored.
example-skill
```

The file ships with only comments, which means the approver approves nothing
until an operator adds a skill. A missing or malformed allowlist is a
configuration error, not an empty approval. The service never edits its own
allowlist; changes are a reviewed operational step.

## Review policy

Before deciding, the approver checks the archive, the manifest, identity and
base version, secrets, prompt injection and policy bypass, executable content,
hidden Unicode, and a `verify` command that it never executes. It rejects the
policy paths `AGENTS.md`, `CLAUDE.md`, `rules.yaml`, `opencode.json`, `.env` and
anything under `.github/`, `.claude/` or `.opencode/`. Only `SKILL.md` and the
files declared by the manifest may be present.

Decisions are `approved`, `rejected`, `held`, `skipped`, `unchanged`,
`conflict`, `would_approve`/`would_reject` in dry-run, and `error`. A `held` or
`conflict` outcome means a human has to look; it never turns into an approval
on a later run without a state change.

## Revision binding

Approval is bound to an exact revision:

1. Reload the submission before deciding.
2. Require the same revision, the same `pending_review` status and the same base
   version that were reviewed.
3. Send that exact `expected_revision` with the decision. An omitted revision
   is treated as `0` by the API, which is not a wildcard.
4. A `409` is never retried; the submission is re-read on the next run.

This prevents approving bytes that were changed after the review. The state
file is keyed by submission and revision and also caches archive digests, so a
restart does not re-approve the same revision.

## Container

`approver/Dockerfile` builds a slim image that runs as a non-root user. A
minimal deployment:

```bash
docker run --rm \
  --read-only \
  -v approver-state:/state \
  --env-file approver.env \
  example/autolearn-approver:local \
  python -m approver run --max-submissions 20
```

`approver.env` contains references only, for example
`APPROVER_ADMIN_KEY_REF=env:APPROVER_ADMIN_KEY`, plus the actual variables
injected by your secret mechanism. Mount the state file on a writable volume,
keep the image disposable, and do not pass the agent's environment file.

## Operating

- Run `check-config` and `--dry-run` on a new deployment first.
- Start with a low `--max-submissions` and concurrency `1`; raise them only
  after the limiter behavior is confirmed.
- Alert on exit code `1`, repeated `2` and any `error` decision.
- Log metadata is enough to audit decisions; do not enable body logging.
- Rotation: replace the administrator key first, then the submitter key, then
  restart the service.

## Unverified deployment facts

The source contract is pinned, but the following can only be confirmed on a
real deployment: that the administrator key is the only way to approve, that
the hub returns the documented `409` on revision changes, that publish and
restore have the effects described, that the limiter and upload caps are
actually configured, and that TLS and the private network path are what you
expect. Until then, treat the approver as reviewed-but-unproven and keep
`skills.backend: local` if approval is a hard requirement.
