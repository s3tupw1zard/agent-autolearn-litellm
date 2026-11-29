# Supported harness versions

Autolearn ships three integration surfaces and one shared core. Local mode works
on all of them. Central mode has one harness restriction: recall injection is
implemented only for OpenCode v2.

|Harness|Entry point|Registered as|Status|
|---|---|---|---|
|OpenCode v1|`plugin/autolearn.js`|`plugin` key in `opencode.json`|supported; local features and review wiring|
|OpenCode v2|`plugin/autolearn-v2.js`|`plugins` entry|supported; source-verified against OpenCode 2.4.2|
|pi|`plugin/autolearn-pi.ts`|`~/.pi/agent/extensions/`|supported; local features and review wiring|
|shared core|`plugin/autolearn-core.mjs`|imported, never loaded as a plugin|version-neutral|

`install.sh` installs for every harness it detects, so a machine with both v1
and v2 gets both entries; the harness chooses which one it loads.

## What OpenCode 2.4.2 verification covers

The V2 behavior was derived from the OpenCode 2.4.2 binary and pinned in
[the V2 lifecycle design](../designs/litellm-integration/v2-lifecycle.md):

- `Session.Info` with `parentID`, `fork`, `location`, `subpath`, `agent`,
  `title` and `metadata`, and the two observed `session.created` shapes (flat
  and nested `info`);
- `session.deleted` carrying only `sessionID`, and `session.forked` lineage;
- compaction events (`started`, `delta`, `ended`, `failed`) with a durable
  sequence number;
- abort causes `user`, `shutdown`, `superseded` and `inactivity`;
- inbox item types `user`, `synthetic`, `compaction` and `move`;
- plugin APIs `event.subscribe({types})`, `session.hook(...)`,
  `session.list/get/create/remove`, `worktree.transform` and
  `location.directory`;
- no Lead or Goal hierarchy API, therefore no hierarchy is invented.

The integration uses these facts for review-unit bundling (root session plus
children), per-section deduplication, compaction handling and restart
checkpoints (`$AUTOLEARN_HOME/.v2-lifecycle.json`). Reviewer and curator
subtrees are excluded, and history that existed before a fork's compaction is
not re-reviewed.

## Feature matrix

|Feature|OpenCode v1|OpenCode v2|pi|
|---|---|---|---|
|Local memory, retention, review wiring|yes|yes|yes|
|LiteLLM memory backend (CLI side)|yes|yes|yes|
|LiteLLM recall injection|no; warns on startup|yes|no; warns on startup|
|Session lifecycle, fork/compaction dedupe|no|yes|no|
|Automatic skill reload after sync|harness-defined|verified watcher behavior|harness-defined|
|Skills Hub and approver (CLI/service)|yes|yes|yes|
|Optional decisions (CLI/reviewer)|yes|yes|yes|

The warning in v1 and pi is deliberate: the plugin detects a remote memory
backend and says that recall requires the v2 plugin instead of silently
injecting nothing. Memory commands still work from the CLI on those harnesses.

## Version boundaries

- OpenCode **2.4.2** is the verified V2 boundary. A later 2.x release may add
  events or change envelope shapes; the lifecycle module ignores unknown event
  types and unknown fields, but that is tolerance, not verification.
- OpenCode **v1** and **pi** behavior is unchanged by this integration. Their
  plugins keep the local context path.
- The legacy encrypted-sync E2E tests require Bun and are the six pre-existing
  errors in the Python suite when Bun is missing. They are unrelated to central
  mode; do not install Bun only to remove them.
- Node.js is needed for the plugin test files, not at runtime.

## Open items

Live event envelopes from a real v2 session, cross-device concurrency and
worktree project labelling were not captured. The plugin modules are
synthetic-tested (23 lifecycle checks, 5 recall checks); treat the V2 event
contract as source-verified and staging-open, not production-proven. See
[staging](staging.md).
