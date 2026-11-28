# A10: automatic skill synchronization

Status: implemented for the `skills.backend: litellm` mode. The sync command is
explicit; nothing runs it on a timer and local mode is unchanged. The contract
below is verified against the local fake hub and synthetic archives only. No
authenticated call against a deployed LiteLLM proxy was made; see
[open risks](#open-risks-and-deployment-gates).

Code: [`skills/autolearn/scripts/skill_sync.py`](../../../skills/autolearn/scripts/skill_sync.py),
CLI wiring in [`autolearn.py`](../../../skills/autolearn/scripts/autolearn.py),
tests in [`test_skill_sync.py`](../../../skills/autolearn/scripts/test_skill_sync.py).
The wire contract of the hub and archive validation belong to
[A08](skills-hub.md); this document covers installation, update detection,
recovery and reload policy.

## Identity and route boundary

Sync uses the same restricted **storage key** as the rest of the agent
(`litellm.storage_key_ref`). It never reads the approver admin reference and
never imports `approver/`. `SkillsHubClient` is constructed with the default
`allow_admin_routes=False`; admin-only methods raise a configuration error if
called.

The only routes used are:

| Route | Purpose |
|---|---|
| `GET /skill-hub/skills` | Authorized catalog with pagination (`next_offset`) |
| `GET /skill-hub/skills/{name}` | Detail fallback when the list omits the archive digest |
| `GET /skill-hub/skills/{name}/archive?digest=sha256:…` | Download of the published archive |

No submission, approval, publication, restore, upload or delete route is
called. `GET /content` is reserved for A08's `read`/`replace` flows; sync
downloads the ZIP so it can validate the exact archive that the digest
identifies.

Listing returns the skills the key is authorized to see. Public discovery and
`security_scan_passed` filters are not prerequisites; the catalog is not
treated as an installability guarantee either (see
[contracts](contracts.md#native-skills-hub)).

## Scope: which skills sync

Sync touches a name only when it is **known as auto-managed**:

1. `.usage.json` has an entry with `created_by: autolearn` (the marker written
   by A08 create, patch and sync), or
2. the name is explicitly allowlisted for the active project in the persona's
   `skill-sync-allowlist.json` (`project` is `*` or the active project label).

Everything else is out of scope: names with `tracked-manual`, foreign
provenance, unknown entries, or a directory that exists without a managed usage
entry are never replaced. A manual discovery symlink with the same name also
blocks installation (`skipped`, and the name is persisted in the state's
`manual` list). This separation is recorded persistently in
`.skill-sync-state.json`, not inferred again on every run.

The allowlist is per persona at `P/skill-sync-allowlist.json`:

```json
{
  "skills": {
    "release-notes": {"project": "global"},
    "house-style": {"project": "*"}
  }
}
```

`--allow NAME` adds the name for the active project and persists the file
before the hub is contacted (except with `--dry-run`). Project labels are local
routing, not a server-side grant; the hub still authorizes by storage key.
Persona isolation comes from `P/skills`, `P/skill-sync-allowlist.json` and the
per-persona state/lock files.

## Sync flow

For every name in scope:

1. **Local conflict check.** Refuse a manual/foreign usage entry, an existing
   target without a managed usage entry, a target that is not a regular
   directory (for example a symlink), or a manual discovery entry.
2. **Catalog lookup.** Missing from the authorized list means `skipped`
   ("not visible"), not deactivated. If the list entry has no valid
   `digest`/`archive_digest`, fetch the detail route once; the detail metadata
   is used when it supplies a digest.
3. **Inactive check.** `archived`, `disabled`, `unpublished`, `is_active:
   false` or `enabled: false` means *deactivate locally* (step 7). A skill that
   is merely absent from the list is left alone.
4. **No-op check.** If the local target is a real directory, the hub digest
   equals the recorded digest, the version equals the recorded version, and
   the recorded hub revision (`updated_at`, else `revision`/`etag`) matches,
   the run reports `unchanged` and downloads nothing. The discovery link is
   repaired if it is missing.
5. **Download and validate.** `download_archive(name, digest=…)` requests the
   archive by digest. A08's client rejects an empty or mismatched ETag, a body
   whose digest differs from the ETag, and a body whose digest differs from the
   requested digest. A10 additionally requires `sha256:`-shaped metadata and
   compares the returned digest to the catalog digest. The body is parsed in
   memory with `extract_skill_archive(..., only_manifest=True)`, which enforces
   the ZIP limits (10 MiB compressed, 50 MiB unpacked, 1000 entries, 10 MiB per
   file, 1 MiB manifest), rejects absolute/backslash/drive/dot paths,
   duplicate names, encryption, non-file entry types and supporting files, and
   requires a root `SKILL.md`. `parse_skill` then enforces the published
   frontmatter: valid name, `created_by: autolearn`, ISO `created_at`, and no
   unknown fields. Nothing is written before all of this succeeds.
6. **Install or update.** A staging directory `.sync-<name>-<uuid>.tmp` is
   created inside the managed root, `SKILL.md` is written with mode 0644 and
   `fsync`, then directory renames swap it into place. A previous directory is
   first renamed to `.sync-<name>-<uuid>.old`; if the second rename fails the
   old directory is restored, and the run fails closed. If restoration itself
   fails, the backup is deliberately kept on disk (the last good copy) and the
   error is reported. The discovery symlink is created/replaced atomically via
   a temporary symlink and `os.replace`; it only ever points inside the
   persona's `skills/` root.
7. **Deactivate.** When the hub marks a skill inactive, the live directory is
   renamed into `P/skills/.archive/<name>` (never deleted). An existing archive
   copy is kept under `<name>.previous-<utc>-<rand>`. The discovery link is
   removed only if it resolves inside the managed root. `.usage.json` gets
   `state: archived` and `archived_at`; the state records the last good version
   and digest. A second run reports `skipped` ("already deactivated").
8. **Persist.** After all names, `.skill-sync-state.json` and `.usage.json`
   are written atomically (0600 temp file, `fsync`, `os.replace`). A crash
   between the directory swap and the state write leaves a correct installation
   with an older state record; the next run detects the digest/revision change
   and either reinstalls the same bytes or reports `metadata`/`unchanged` — it
   does not lose the last good copy.

The whole run is one persona-scoped cycle. It is not a daemon, does not start
another learning loop and does not schedule itself. A local lock
(`P/skill-sync.lock`, `O_CREAT|O_EXCL`) prevents two syncs of the same persona
from overlapping. The lock is not reaped automatically after a hard crash; if
the command reports `another skill sync is already running`, verify no sync is
alive and remove the stale lock file.

## Rollback and last-good semantics

`last_good` is the last successfully installed or observed active revision:

```json
{
  "state": "active",
  "version": "1.4.0",
  "digest": "sha256:…",
  "hub_revision": "2026-04-01T10:00:00+00:00",
  "installed_at": "…",
  "last_seen_at": "…",
  "last_good": {"version": "1.4.0", "digest": "sha256:…", "path": "…/skills/name"}
}
```

- A failed download, digest/ETag mismatch, invalid archive, failed swap or hub
  error never changes the live directory. The previous installation remains
  active and `last_good` is unchanged; the failure is reported with exit code 3
  (integrity) or 4 (deferred/offline).
- A deactivated skill moves the last good bytes to
  `P/skills/.archive/<name>` and points `last_good.path` there. Restoring is a
  deliberate local operation (move the directory back and re-link, or
  re-publish and sync); there is no implicit restore path, and sync never
  deletes archives.
- `--offline` and hub-listing failures report `offline`/`deferred` and leave the
  current installation untouched. `--offline` is a hard local switch: it does
  not even list, so it cannot discover new skills.
- There is no server-side CAS on skill content. Sync does not write to the hub;
  a concurrent publication is detected by digest/revision mismatch and fails
  closed rather than overwriting anything server-side.

## CLI contract

```bash
python skills/autolearn/scripts/autolearn.py [--persona NAME] skill sync \
  [--dry-run] [--json] [--offline] [--allow NAME ...]
```

`skill sync` runs only when `skills.backend: litellm`; otherwise it exits 1.
It also refuses to run while the legacy encrypted sync is configured
(`AUTOLEARN_SYNC_API_KEY` set), so two writers cannot replicate the same skill
data. The normal `require_skills_backend` check runs first, so a missing
storage key/base URL fails before any local change.

| Flag | Effect |
|---|---|
| `--dry-run` | Full read/validate path, no writes: no state, usage, allowlist, staging directory, discovery link or lock. Reports `would-install`, `would-update`, `would-deactivate`. |
| `--json` | Machine-readable report (`persona`, `project`, `dry_run`, `exit_code`, `entries`). |
| `--offline` | No hub contact; reports `offline` per name from the state. Exit 4. |
| `--allow NAME` | Adds `NAME` to the persona allowlist for the active project before syncing. Repeatable. |

Exit codes:

| Code | Meaning |
|---|---|
| 0 | All entries `installed`, `updated`, `metadata`, `unchanged`, `deactivated`, `skipped` or `noop` |
| 1 | Configuration error (wrong backend, missing storage settings, legacy sync enabled, unreadable/malformed state or allowlist) |
| 2 | CLI usage error (argparse, unknown flag, invalid name) |
| 3 | Integrity failure: digest/ETag mismatch, invalid archive, rejected manifest, local install/link failure |
| 4 | Partial/offline: hub listing or a per-skill call was deferred (`offline`, `deferred`, 429/5xx) and the last good version remains active |

Text report example:

```
Skill sync (default/global)
  release-notes: updated 1.4.0: revision 2026-04-01T10:00:00+00:00
  house-style: unchanged 1.2.0: digest and revision unchanged
Result: exit 0
```

### Library contract

`SyncPaths.for_persona(persona_dir, discovery_dir)` derives all local paths.
`run_sync(config, paths, *, persona, project, allow=(), dry_run=False,
offline=False, client=None, environ=None)` runs one cycle and returns a
`SyncReport`; it does not raise for per-skill hub failures. `run_sync_locked`
adds the persona lock (disabled for dry runs). `client` is injectable for tests
and must expose `list_skills`, `get_skill`, `download_archive` and `close` only
when owned. `SyncReport.exit_code` implements the table above;
`SyncReport.to_dict()` is the JSON shape.

State file `P/skills/.skill-sync-state.json`:

```json
{
  "version": 1,
  "persona": "default",
  "project": "global",
  "updated_at": "…",
  "manual": ["manual-skill"],
  "skills": {"name": {"state": "active", "version": "…", "digest": "sha256:…",
                       "hub_revision": "…", "installed_at": "…", "last_seen_at": "…",
                       "last_good": {"version": "…", "digest": "sha256:…", "path": "…"}}}
}
```

## Failure matrix

| Condition | Action | Local effect | Exit |
|---|---|---|---|
| Hub list unreachable/timeout/5xx | `offline` if last good active, else `deferred` | unchanged | 4 |
| Detail route 404 for a listed skill | fall back to list metadata; missing digest still downloads and compares body | unchanged/updated only after validation | 0/3 |
| Archive 404 or digest not served | `rejected` | unchanged, last good active | 3 |
| ETag empty/mismatched | `rejected` before parse | unchanged | 3 |
| Body digest ≠ catalog digest | `rejected` | unchanged | 3 |
| Path traversal, symlink entry, encryption, limits, missing root SKILL.md, supporting files | `rejected` | unchanged | 3 |
| Frontmatter invalid or `created_by` not `autolearn` | `rejected` | unchanged | 3 |
| 429 with `Retry-After` | `deferred` (transport retries safe GETs within budget) | unchanged | 4 |
| 401/403 | `deferred`/`failed` without retry | unchanged | 3 |
| Rename/swap failure | `failed`; previous directory restored; if restore fails, backup kept | last good preserved | 3 |
| Discovery link creation failure | `failed` after a successful install; next run repairs the link | skill installed, link missing | 3 |
| Hub marks archived/disabled | `deactivated` | moved to `.archive`, link removed, usage archived | 0 |
| Skill absent from authorized catalog | `skipped` "not visible" | unchanged (no deletion) | 0 |
| Local manual/foreign skill or discovery entry | `skipped`, persisted in `manual` | untouched | 0 |
| Lock held | `SkillSyncLocked` | no changes | 1 |
| `AUTOLEARN_SYNC_API_KEY` set | configuration error | no changes | 1 |
| `skills.backend: local` | configuration error | local behavior unchanged | 1 |

## OpenCode V2 reload behavior

Evidence was collected from the installed OpenCode 2.4.2 binary
(`~/.opencode/bin/opencode`, a Bun-compiled executable) and the local
configuration, without starting, killing or restarting a session. Names below
are the identifiers preserved in the binary; byte offsets are from that build.

- `ConfigDiscovery.discover` adds the global `~/.agents` and `~/.claude`
  directories and the project equivalents. `ConfigCompatibilityPlugin.refresh`
  maps each to its `skills/` subdirectory and scans it with `SkillScan.scan`.
  With the default global config directory this covers `~/.agents/skills`,
  `~/.claude/skills`, `<global config>/skills` (normally
  `~/.config/opencode/skills`), and the project's `.agents/skills`,
  `.claude/skills` and `.opencode/skills`.
- `SkillScan.scan` walks recursively (depth ≤ 6), ignores dot entries, records a
  directory containing `SKILL.md` and does not descend further, and follows
  symlinked entries via `stat`. A top-level `*.md` is also a skill.
  `ConfigSkillPlugin` (`id: "opencode.config.skill"`) builds the skill map.
- `ConfigSkillPlugin.watch` subscribes to filesystem events for each source
  directory, ignores `**/.*` and `**/.*/**`, and debounces for 100 ms before
  re-scanning and calling the skill registry's reload. If a source directory
  does not exist yet, it watches the nearest existing parent and re-arms after
  creation.
- On reload, `SkillInstructions` publishes a live context update. The binary
  contains the exact texts: "The available skills have changed. This list
  supersedes the previous available skills list.", per-entry add/change
  notices, and "The following skill IDs are no longer available and must not be
  used." A removed skill is therefore withdrawn from the model context rather
  than silently kept.
- `mcp.skills.changed` is a separate MCP-server event and is not the
  filesystem path.

Operational consequence: when sync creates or atomically replaces a discovery
symlink in a root OpenCode scans, a **running session** is expected to pick up
the new `SKILL.md` through the directory watcher within roughly the debounce
interval, without a restart or session kill. A session that starts later scans
at startup. The sync never restarts, kills or messages a session.

Caveats backed by the same evidence:

- Names beginning with `.` are ignored by the watcher. Synced names are valid
  lowercase skill names, so this does not apply unless the discovery root
  itself is hidden from the watcher.
- The root must be one OpenCode actually scans. The default
  `~/.agents/skills` (or `AGENTS_SKILLS_DIR`) is the intended link. If
  `AGENTS_SKILLS_DIR` points outside the configured `.agents`/`.claude`/
  `.opencode` roots, sync still installs, but OpenCode will not discover it
  until its configuration includes that root.
- The watcher follows symlinked skill directories, which is how the managed
  link works. A manual file or directory at the same link path is never
  replaced by sync.
- The `/api/v2/skills`, `/api/experimental/skill` and `/api/skills` endpoints
  returned 404 on this build, and the web `/skills` page is not a JSON API, so
  this conclusion rests on the binary's discovery/watch code, not an HTTP
  contract.

## Open risks and deployment gates

- **No live verification.** The hub, database, limiter, allowed routes and
  private/disabled visibility were never exercised against a deployed proxy.
  A08's deployment gates still apply. In particular, 429/503 behavior,
  `updated_at` presence on legacy rows, whether the list includes a digest and
  whether a downloadable archive exists for every published version are
  deployment facts.
- **Download accounting.** Each archive download is recorded by the hub; sync
  avoids downloads when digest, version and revision match, but there is no
  polling schedule in A10. A caller decides the cadence.
- **Opaque versions.** Version IDs are opaque and some historical versions are
  source references rather than downloadable archives (see
  [contracts.md](contracts.md#native-skills-hub)). Sync therefore uses the published
  revision plus the archive digest as content identity and keeps the last good
  copy locally instead of walking the version history during every update
  check. The versions routes remain available to A08/A09 tooling.
- **No conditional GET.** The client verifies the returned ETag and digest but
  does not send `If-None-Match`; an unchanged revision that fails the local
  no-op test is downloaded and validated again, then reported `metadata`/
  `unchanged` without reinstalling.
- **Discovery shadowing.** The scan is first-seen-wins across roots. Sync only
  manages its link inside one root; another manual install with the same name
  in an earlier root can shadow it. Sync deliberately does not scan and delete
  foreign roots.
- **Crash recovery.** Directory swaps are atomic at the rename level, and the
  state/usage files are atomically replaced, but there is no directory fsync
  and no cross-file transaction. A stale lock after a hard crash must be
  removed manually after verifying no sync is running. State is repairable from
  the next successful run.
- **Concurrent non-sync writers.** The lock serializes sync runs only. A08
  upload/replace or a manual patch made while a sync is running is resolved by
  digest/revision comparison, not by a shared lock; the loser fails closed.

## Expectations for A11

- Keep learning writes (memory, wiki, rules, proposals, verdicts, Inspector)
  on their A02/A04/A07 paths; sync must not become a second learning writer.
- If A11 schedules sync, add bounded backoff, stale-lock recovery and
  observability (last run, deferred names) without running concurrently with
  the legacy sync.
- Surface `rejected`/`deferred` and deactivations to the operator; do not
  auto-delete or auto-restore archived skills.
- When a real deployment is available, turn the above deployment questions into
  contract tests (private grant, list pagination with digest, 429 with
  `Retry-After`, 503) before enabling a schedule.
