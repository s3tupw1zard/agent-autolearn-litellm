# Roles and keys

Central mode uses two separate credentials for the agent and a third identity
for the approval service. The separation is deliberate: the agent must not be
able to publish, approve, delete or restore skills, and an inference key must
not be usable for storage writes.

|Role|Reference|Routes|Used by|Never used by|
|---|---|---|---|---|
|Storage|`litellm.storage_key_ref`|`/v1/memory`, `/skill-hub/*` (read + upload + submission edit)|CLI, recall, skill sync, plugin subprocess|reviewer subprocess environment, approver|
|Inference|`litellm.model_key_ref`|model aliases, `/v1/embeddings` (unused), `/v1/decisions`|optional decisions client, model calls|storage or approval operations|
|Approver administrator|`APPROVER_ADMIN_KEY_REF`|`/skill-hub/*` admin routes: approve, reject, publish, unpublish, delete, restore|approver service only|agent, plugin, CLI, reviewer|

Approver submission work additionally uses a submitter key
(`APPROVER_SUBMITTER_KEY_REF`), which is a storage-role key with the submitter
identity. It is separate from the agent's storage key so that the approver can
verify the server-side submitter identity of a submission.

## Reference syntax

All three are environment references:

```yaml
litellm:
  storage_key_ref: env:AUTOLEARN_LITELLM_STORAGE_KEY
  model_key_ref: env:AUTOLEARN_LITELLM_MODEL_KEY
```

- Only the named variable is read, only at the point of use.
- Storage and model references must differ.
- References whose name contains the components `ADMIN`, `MASTER` or `REF` are
  rejected for the agent roles.
- Raw credentials in YAML are rejected.
- The parser cannot detect an administrator credential that was renamed into an
  allowed variable. Provisioning, not parsing, keeps the roles apart.

The approver reads its own variables directly
(`APPROVER_ADMIN_KEY_REF`, `APPROVER_SUBMITTER_KEY_REF`, each `env:NAME`) and
refuses to start if they resolve to the same value or if the admin reference
lies in the `AUTOLEARN_*` namespace.

## Scope is not authorization

`memory.scope` selects whether records carry a user or a team visibility tuple.
It does not make a key more or less powerful. The proxy decides visibility and
write access:

- A user-scoped record is visible to its `user_id`.
- A team-scoped record is visible to its `team_id`; writes remain owner-only.
- An administrator sees everything. The agent never holds an administrator
  key, so an agent cannot list other users' records even if a bug in the client
  asked for them.
- Creating a record with ordinary credentials stamps the caller's identifiers;
  the client cannot forge another owner.

Before the first proxy operation the memory backend calls `/key/info` with the
storage key to confirm the key is usable and to learn its identity. The
preflight carries no query string and no body.

## Rotation

1. Create the replacement key with the same restricted role.
2. Update the environment variable in the deployment.
3. Restart the agent/plugin processes; the client resolves the reference per
   attempt, so a long-lived process picks up the new value on the next logical
   request after restart.
4. Revoke the old key.
5. The approver is rotated independently, admin key first, then submitter.

Rotate after any suspected disclosure, and never copy a key into a ticket, a
log, a screenshot or a `litellm.yaml`.

## Deployment gates

These items must be confirmed on your own deployment. The source-pinned
behavior is known; the deployment behavior is not.

|Gate|Confirm|Status in this repository|
|---|---|---|
|Database|LiteLLM has PostgreSQL configured; `/v1/memory` and `/skill-hub/*` do not answer `503`|unverified|
|Schema/migrations|The pinned LiteLLM version's memory and skill tables are migrated|unverified|
|Allowed routes|The proxy allows exactly `/v1/memory`, `/skill-hub/*` and, if enabled, `/v1/decisions`|unverified|
|Key scoping|Restricted keys are limited server-side to those routes and to the intended user/team|unverified; key scope is a deployment feature, not something the client can prove|
|Rate limiter|The v3 limiter is active and the documented upload/pending limits apply|unverified|
|Upload caps|Compressed 10 MiB, 1000 entries, 50 MiB unpacked, 10 MiB per file, 1 MiB manifest|documented in source; deployment values unverified|
|TLS|A valid certificate chain; no plaintext HTTP outside loopback|unverified|
|Model alias|The decision alias exists and is restricted to the intended model|unverified|
|Approver isolation|Its own host/container, private network path, state volume, admin key not exposed to the agent|unverified|

A failed gate is a blocker, not a warning: keep the affected backend `local`
until it is confirmed. Enabling `litellm` with an unconfirmed gate fails closed
at runtime, but the failure may be a `403`, a `503` or a missing route rather
than a clear configuration error.

## What the keys can still do

Even with least-privilege keys, the storage key can read and write the memory
records of its user and upload skill submissions. A compromised agent key is
therefore a data-scope incident, not only a local one. Treat the proxy's audit
log as part of the security perimeter, and rely on server-side RBAC for
destructive operations rather than on the client library refusing them.
