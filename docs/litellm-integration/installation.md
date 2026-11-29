# Installation

The installer wires the plugins, the skill tree and the `opencode.json`
entries. It never configures a LiteLLM proxy, never creates a key and never
enables a remote backend on its own. Central mode is a deliberate second step.

## Prerequisites

|Requirement|Why|Notes|
|---|---|---|
|Python 3.11 or newer|CLI, tests, approver|`python3 --version`|
|`uv`|runs the CLI and the test suites without a project environment|`uv --version`|
|OpenCode v1 or v2|harness for the plugins|see [supported versions](supported-versions.md)|
|Node.js|only for the plugin test files|`node --version`|
|Bun|OpenCode v1 plugin runtime and the legacy sync-server tests|not needed for the LiteLLM backend; do not install it just for the Python suites|
|A reachable proxy|only for central mode|you operate it; this repository does not ship one|
|A PostgreSQL-backed LiteLLM instance|only for the Skills Hub|the hub returns `503` without a database|

No vector database, search service or message queue is required. The
integration deliberately uses only the memory and Skills Hub APIs of LiteLLM.

## Install the harness integration

```bash
git clone <repository-url> agent-autolearn
cd agent-autolearn
bash install.sh              # installs for every harness detected on the machine
bash install.sh /path/to/repo  # or point at an existing clone
```

The script:

1. copies `plugin/autolearn.js`, `plugin/autolearn-v2.js` and the shared
   `plugin/autolearn-core.mjs` into `~/.config/opencode/plugins/`, and the pi
   extension plus the core into `~/.pi/agent/extensions/` (harmless when pi is
   not installed);
2. replaces the managed skill directory `~/.agents/skills/autolearn` with the
   version from the repository;
3. patches `~/.config/opencode/opencode.json`: adds the `plugin` entry for
   OpenCode v1 and the `plugins` entry for v2, removes superseded
   `memory.md` instructions, adds `memory.context.md` **only in local mode**,
   and registers the `autolearn-reviewer` agent;
4. runs `init`, retention scoring and a first context composition in local
   mode, and skips those local bootstrap steps when a remote backend is
   already configured, because they write to local stores;
5. verifies that the expected files exist.

The installer reads the backend through
`autolearn memory compose --backend-only` when `AUTOLEARN_MEMORY_BACKEND` is
set or `$AUTOLEARN_HOME/litellm.yaml` exists. That call needs `uv`; the
installer stops with an error instead of guessing.

## Enable central mode

```bash
# 1. Copy and edit the example configuration.
mkdir -p "${AUTOLEARN_HOME:-$HOME/.autolearn}"
cp docs/litellm-integration/litellm.example.yaml \
   "${AUTOLEARN_HOME:-$HOME/.autolearn}/litellm.yaml"

# 2. Export the two least-privilege keys in the environment that runs the
#    agent, the CLI and the plugin (see permissions.md).
export AUTOLEARN_LITELLM_STORAGE_KEY='<storage-key>'
export AUTOLEARN_LITELLM_MODEL_KEY='<inference-key>'

# 3. Verify connectivity and scope before writing anything.
uv run skills/autolearn/scripts/autolearn.py memory status
uv run skills/autolearn/scripts/autolearn.py memory import --dry-run

# 4. Only now select the backends in litellm.yaml and re-run the installer.
bash install.sh
```

`memory status` reports the effective backend, the proxy origin, whether a
usable storage key reference was found and whether a legacy sync key is still
set. It does not print the credential.

Do not put secrets in `litellm.yaml`. Every key field is a reference such as
`env:AUTOLEARN_LITELLM_STORAGE_KEY`; the loader resolves only the named
variable and only at the point of use.

## Install the approver separately

The approver is a standalone service with no third-party runtime
dependencies. It must run under its own identity and with its own administrator
key, not in the agent's environment:

```bash
python3 -m approver check-config
python3 -m approver run --dry-run
```

See [approver deployment](approver-deployment.md) for configuration, the
container and the allowlist.

## Verify the installation

```bash
# Python suites: expected 446 passed, 3 skipped, 62 subtests, and 6 errors in
# the legacy encrypted-sync E2E module when Bun is absent (pre-existing).
uv run --no-project --with pytest --with pyyaml --with python-slugify \
  --with cryptography --with keyring --with keyrings.alt --with requests \
  --with flask pytest -q skills/autolearn/scripts

# Approver suite: expected 84 passed.
uv run --no-project --with pytest pytest -q approver

# Plugin suites: 60, 5 and 23 passing checks respectively.
node plugin/test_curator_trigger.mjs
node plugin/test_recall.mjs
node plugin/test_v2_lifecycle.mjs
```

The three skipped tests are the opt-in staging contract checks; they stay
skipped until a confirmed non-production target exists
([staging gate](staging.md)). The six Bun errors come from
`test_sync_e2e.py` and are unrelated to central mode.

## Upgrade

Re-run `bash install.sh` after pulling a new revision. The installer replaces
only the managed skill directory and its own `opencode.json` entries; persona
data, approver state and any `litellm.yaml` are left untouched.

## Rollback to local mode

1. Stop agents that might write, then set `memory.backend` and
   `skills.backend` back to `local` in `litellm.yaml` (or remove the file).
2. Export the central lane while it is still reachable:
   `autolearn memory export --output <file>.jsonl`.
3. Import the export into the local registry only with the explicit command;
   nothing merges automatically.
4. Re-run `bash install.sh` so the local `memory.context.md` instruction is
   restored.
5. If a write journal still holds entries, inspect `autolearn queue status`
   before removing it. Pending writes are not replayed into local storage.

Rollback never deletes remote records. Cleanup of the proxy database is a
manual administrator action outside this repository.
