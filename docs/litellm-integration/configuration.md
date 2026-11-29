# Configuration

Autolearn reads one optional YAML document,
`${AUTOLEARN_HOME:-$HOME/.autolearn}/litellm.yaml`, shared by all personas.
Without it, everything stays local. The installer never creates it.

A complete example with placeholders ships as
[`litellm.example.yaml`](litellm.example.yaml). The full field table with
accepted ranges and the implementation notes are in
[the design record](../designs/litellm-integration/configuration.md); this page
covers what you need to deploy it.

## Precedence

1. Scalar environment overrides named `AUTOLEARN_<SECTION>_<FIELD>`, for
   example `AUTOLEARN_MEMORY_BACKEND` or
   `AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY`. An empty override is an error. The
   two identity maps are YAML-only.
2. `litellm.yaml`.
3. For `budgets` only: matching flat keys in the persona's `config.yaml`
   (legacy compatibility).
4. Built-in defaults.

`--persona` and `.default_persona` still choose the local persona; the YAML
only maps that persona to a remote label.

## Minimal configuration

```yaml
memory: {backend: local, scope: user, conflict_strategy: immutable_events}
skills: {backend: local}
litellm:
  base_url: https://proxy.example
  storage_key_ref: env:AUTOLEARN_LITELLM_STORAGE_KEY
  model_key_ref: env:AUTOLEARN_LITELLM_MODEL_KEY
identity:
  personas: {default: personal}
  projects: {example-project: default}
```

`memory.backend` and `skills.backend` are independent. You can centralize
memory while keeping skills in the persona tree, or the reverse. Both default
to `local`.

## Fields that change behavior

|Field|Default|Effect when set|
|---|---|---|
|`memory.backend`|`local`|`litellm` routes memory commands and recall through `/v1/memory`. No local fallback.|
|`skills.backend`|`local`|`litellm` routes skill creation through Skills Hub submissions.|
|`memory.scope`|`user`|`team` adds the team identifier to record visibility. Authorization is still enforced by the proxy; this is not a grant.|
|`litellm.base_url`|unset|Proxy origin only. HTTPS, or HTTP for loopback development. No path, query, userinfo or fragment.|
|`litellm.storage_key_ref`|unset|Reference to the storage-role key (memory and Skills Hub).|
|`litellm.model_key_ref`|unset|Reference to the inference-role key (model aliases).|
|`litellm.offline`|`fail`|`read_cache` allows a bounded, explicitly enabled stale snapshot on connection, timeout, `429` or `5xx`; it never allows offline writes.|
|`litellm.cache_ttl_seconds`|`300` in LiteLLM mode|Session snapshot lifetime; `0` disables snapshots and is incompatible with `read_cache`.|
|`budgets.*`|local values, LiteLLM-specific overlaps|See [costs](costs.md) for the effective starting limits.|
|`decisions.*`|disabled|Opt-in advisory model calls; see [costs](costs.md) and the [design record](../designs/litellm-integration/decisions.md).|

The example file contains the remaining timeouts, retry and budget fields with
their defaults, so you can keep or edit them without looking them up.

## Key references

Every key field accepts only a reference of the form `env:NAME`, and only names
matching the role's prefix. The loader rejects references containing `ADMIN`,
`MASTER` or `REF` as name components, and rejects raw credentials. The storage
and model references must be distinct.

- The **storage** key is used for `/v1/memory` and `/skill-hub/*`.
- The **inference** key is used for model aliases and `/v1/decisions`.
- The **approver administrator** key never appears in `litellm.yaml`; it
  belongs to the approver service environment only.

See [roles and keys](permissions.md) for the full separation rules.

## Validation and failure behavior

- Malformed YAML, duplicate keys, unknown sections or keys, and invalid
  effective values reject the whole document. The error names the known
  section or field and the expected format.
- Error messages never echo YAML values, environment values, paths, unknown
  keys or credential references.
- An unset or unusable key reference makes a selected remote backend report
  "not configured" instead of falling back. The model key is never substituted
  for the storage key.
- Unrelated environment variables and legacy flat keys outside the budget view
  are ignored by this loader and stay available to their existing consumers.

## Environment overrides

Only the scalar fields listed above are overridable, using the uppercase path,
for example:

```bash
export AUTOLEARN_MEMORY_BACKEND=litellm
export AUTOLEARN_LITELLM_BASE_URL=https://proxy.example
export AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY=20
```

Identity maps (`identity.personas`, `identity.projects`) are YAML-only. Values
are 1–128 ASCII letters, digits, `.`, `_` or `-`, must start with a letter or
digit, and are labels rather than paths or permissions.

## What this file does not do

It does not provision the proxy, create keys, install the approver, enable
staging tests or grant scope. All four are separate, manual steps described in
[permissions](permissions.md#deployment-gates) and
[staging](staging.md).
