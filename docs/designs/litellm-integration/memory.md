# LiteLLM memory backend (A04)

`memory.backend: litellm` opts the Python memory, user-profile and retention
commands into the remote `MemoryBackend`. `local` remains the default. Remote
CRUD leaves the local registry and its legacy files alone. Inspector, curator,
topic scan and context-file composition still require local memory; their
filesystem artifacts lack remote project scope. Remote writes do not refresh
`memory.context.md`.

## Restricted key and scope

- **User** (default): provision a restricted virtual key bound to a user
  **without** a team. User rows must have that user ID and a null team ID.
- **Team**: provision a restricted virtual key bound to both a user and the
  intended team. This backend reads user-owned rows stamped with that team;
  only the user who owns a row can append events to it or delete it. Another
  member can create a different entity in the same namespace. Team-only,
  ownerless rows are outside this backend's format.

The client calls **`GET /key/info`** without a query parameter, using the
storage key itself, before each operation that accesses the proxy. No user or
team ID is taken from client configuration. Use a restricted storage key with
the required collection and item routes; the model key is never used.
Provision identity and grants separately, and keep the key's user/team binding
unchanged while the client is operating. Introspection describes the key row;
it does not certify that the key has no privileged grants.

At LiteLLM **v1.111.0** (`e3370c9d6152cc4407a55e06c101e3c7dd4168ab`):

- [Virtual-key auth loads by hashed token](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/auth/user_api_key_auth.py#L3119-L3156).
  [Key info defaults to the authenticated token and returns the DB record without its token field](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/management_endpoints/key_management_endpoints.py#L5245-L5288);
  [self-lookup is authorized](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/management_endpoints/key_management_endpoints.py#L8512-L8533) and
  [the route delegates authorization to that handler](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/auth/route_checks.py#L354-L358).
- [Create stamps both authenticated IDs](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L238-L282).
  Supplying a different, non-null ID gives 403; a restricted caller with
  neither ID gets 400. Passing `team_id: null` does not remove a key's team.
- [Server visibility is user **or** team](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L75-L94);
  [invisible item reads return 404](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L388-L426).
  [PUT/DELETE authorize ordinary writers by ownership](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L160-L199),
  with separate admin rules for global or pure-team data. [PUT replaces
  supplied metadata and has no conditional revision check](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L429-L537).
  A04 does not call PUT.

These are source-level facts; deployment grants, custom auth/ingress, database
availability and effective key identity still need restricted staging evidence.

## Keys and schema

```text
v1/<principal>/<persona>/<project>/mem/<id>
v1/<principal>/<persona>/<project>/mem/<id>/evt/<event>
```

Each placeholder is the first 32 lowercase hex digits of SHA-256 over
sorted-key, ASCII-escaped JSON. The principal input is `["user", user_id]` or
`["team", team_id]`; the other inputs are the mapped persona label, logical
project, stable record ID and complete event document, respectively. The CLI
uses `AGENT_PROJECT_NAME` (default `global`), and `identity.projects` enforces a
persona assignment when one exists. Keys are URL-safe ASCII (138 or 175 bytes),
contain no verbatim path, identity, or memory text, and are pseudonyms rather
than secrets. A base record uses `metadata: {"schema_version": 1, "record": …}`
with the complete registry JSON, including unknown fields, and `value` is its
display text. Event rows use the same envelope, with an empty `value` and the
record ID, base `memory_id` (generation), and either a reinforcement day or
field values, their causal parent IDs, and observed reinforcement days.

Prefix filtering is only routing. The client also checks authenticated scope,
exact derived record or event key, and, when present, the saved persona and
project fields. Events must match the base entity's owner and generation.
Persona/project filtering is a client boundary: server credentials that can see
a row can still read it directly, regardless of the prefix.

## Conflict and failure behavior

- [POST reports globally occupied keys as 409](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L285-L328).
  Only an authorized exact GET with canonically equal `value` and record data
  makes a duplicate POST succeed. A hidden/missing or differing row raises
  `ConflictError`; other read-back HTTP errors propagate with their status.
  This makes retries of an identical POST safe after ambiguous failures.
- Field changes append events referencing the field heads they read. Disjoint
  changes and equal concurrent values consolidate; incompatible values from
  concurrent writers surface as 409 during consolidation. Snapshot updates
  detect a conflicting change already visible on reread. A plain update dict
  specifies only the fields it contains. Reinforcement appends are unique by
  day and generation; an explicit weakening can suppress days it observed.
- `save` creates missing rows and merges only mutable fields. It does not
  remove omitted entities or replace immutable text, type, topics or unknown
  fields. A batch may partially succeed. `remove` explicitly hard-deletes the
  base and observed owned events; retry can clean up orphans. There is
  [no tombstone or compare-delete](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L540-L562).
  Coordinate hard deletion with writers: the sequence is not atomic, and a
  late event from a deleted generation can remain without affecting a recreate.
- Collection and entity-event scans ask for 16 rows per page and stop at the
  first empty page, ignoring the count hint. They fail on more than 1,024 raw
  rows or if pagination does not end within 65 requests. Repeated
  identical rows are deduplicated by key. The proxy uses
  [offset pagination without a snapshot](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/memory/memory_endpoints.py#L331-L385),
  so concurrent inserts can shift rows. Missing causal parents fail closed.
  No CAS, global writer ordering, or automatic event compaction is supplied.
- Request JSON is capped at 64 KiB for memory creates and JSON responses at
  4 MiB per request. Transport failures, HTTP status, throttling and protocol
  failures remain distinguishable; upstream details, keys and payloads are
  omitted from error messages and logs. Item 404 maps to absence for lookups;
  authentication or authorization errors are not treated as empty memory.
  No local or cached fallback applies.

**A05:** use scoped records from the backend for local recall ranking and
budgeting; define project-safe rendering without the shared context path.
**A06:** define import, conflict reconciliation, queue/cache, legacy sync
cutover, and recovery. Establish the scope and coordinate writers before
enabling a deployment. Tests for A04 exercise a loopback HTTP proxy only.
