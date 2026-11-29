# Staging and live verification

Every API statement in this documentation is source-pinned and synthetic-tested.
This page describes the one supported way to move the remaining items from
"open" to "confirmed": an opt-in module that talks to a real, isolated staging
proxy.

## The gate

`skills/autolearn/scripts/test_litellm_live_staging.py` is skipped by default.
It runs only when an operator supplies all four variables:

|Variable|Meaning|
|---|---|
|`AUTOLEARN_LITELLM_STAGING=1`|explicit opt-in; any other value keeps the module skipped|
|`AUTOLEARN_LITELLM_STAGING_BASE_URL`|the staging origin, for example `https://staging.example.internal`|
|`AUTOLEARN_LITELLM_STAGING_CONFIRM`|the same hostname, repeated as a deliberate confirmation|
|`AUTOLEARN_LITELLM_STAGING_KEY_REF`|`env:NAME` for the restricted staging credential|

Optional: `AUTOLEARN_LITELLM_STAGING_PERSONA` (default `staging-a15`) and
`AUTOLEARN_LITELLM_STAGING_PROJECT` (default `staging`).

The gate refuses to run when:

- the opt-in variable is not exactly `1`;
- any required value is empty;
- the URL is not a valid origin with a hostname;
- the scheme is not HTTPS (plain HTTP is accepted only for `localhost`,
  `127.0.0.1` or `::1`);
- the confirmation does not repeat the hostname exactly;
- the hostname matches a production-like segment: `prod`, `production` or
  `live`, delimited by `.` or `-` (for example `litellm-prod.example`);
- the key reference is not of the form `env:NAME`.

The credential itself is never read, printed or stored by the tests; they
resolve the reference only when a call needs it.

```bash
AUTOLEARN_LITELLM_STAGING=1 \
AUTOLEARN_LITELLM_STAGING_BASE_URL=https://staging.example.internal \
AUTOLEARN_LITELLM_STAGING_CONFIRM=staging.example.internal \
AUTOLEARN_LITELLM_STAGING_KEY_REF=env:AUTOLEARN_LITELLM_STAGING_KEY \
uv run --no-project --with pytest --with pyyaml --with python-slugify \
  --with cryptography --with keyring --with keyrings.alt --with requests \
  --with flask pytest -q skills/autolearn/scripts/test_litellm_live_staging.py
```

## What the live module touches

- Memory: creates one synthetic record in the staging persona/project lane,
  reads it back, and removes it.
- Skills: read-only checks of the catalog, an archive and its digest/ETag.
- No published skill is created, approved or modified, and no production
  hostname is accepted.

Three cases are marked live-open. They are skipped, not silently passing, and
the skip count stays visible in the normal suite result.

## The live-open list

Confirm these on staging before treating central mode as production-ready:

1. Deployed route shapes for `/v1/memory`, `/skill-hub/*` and, if enabled,
   `/v1/decisions`.
2. `/key/info` scoping: the restricted key reports the expected user/team.
3. `429` and `503` shapes, including `Retry-After`, from the real limiter and a
   database-less hub.
4. The TLS chain and the absence of an intercepting proxy.
5. Real archive bytes: ZIP determinism, digest, ETag and `Cache-Control`.
6. The actual effects of approve, publish, unpublish, delete and restore.
7. The two-writer `409` race, which no synthetic test can create faithfully.
8. A real OpenCode v2 event envelope and compaction sequence.
9. Deadline, parallel-slot and UTC day-boundary behavior under load.
10. The legacy encrypted-sync end-to-end path, which needs Bun.

## The decision this repository cannot make

A16 deliberately does not decide whether staging is provisioned, does not
create keys, and does not enable the gate anywhere. Enabling it requires:

- an isolated staging deployment with its own database and its own restricted
  keys, never production;
- an owner for the staging environment and for cleaning up test records;
- a written confirmation that the hostname is not production, since the gate's
  name heuristic is only a guard, not a guarantee;
- agreement on the retention period for the synthetic staging record.

Until that decision is recorded, keep the module skipped and the affected
requirements marked `live-open` in
[the test matrix](../designs/litellm-integration/test-matrix.md).
