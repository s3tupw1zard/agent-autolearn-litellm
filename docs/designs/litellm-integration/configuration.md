# Autolearn configuration (A02)

The shared Python model is `skills/autolearn/scripts/config.py`. Autolearn uses
local storage by default. Selecting `litellm` for memory enables the
[A04 memory backend](memory.md) on supported commands. LiteLLM skills storage
is reserved for A08. A selected remote backend does not fall back to local storage.

## Sources and precedence

1. Explicit scalar `AUTOLEARN_<SECTION>_<FIELD>` overrides, in uppercase. For
   example, `AUTOLEARN_MEMORY_BACKEND`, `AUTOLEARN_SKILLS_BACKEND`,
   `AUTOLEARN_LITELLM_BASE_URL`, and `AUTOLEARN_BUDGETS_MAX_REVIEWS_PER_DAY`.
   Only the scalar fields listed below are read this way. An empty override is
   an error. The two identity maps are YAML only.
2. Optional **`$AUTOLEARN_HOME/litellm.yaml`** (default home: `~/.autolearn`),
   shared across personas. The installer and `init` need not create it.
3. For `budgets` only: matching flat keys in the selected persona's
   `$AUTOLEARN_HOME/personas/<name>/config.yaml` when supplied to the loader.
4. Built-in defaults.

`--persona` and the existing `.default_persona` selection still choose the
local persona. `AUTOLEARN_HOME`, `AGENTS_SKILLS_DIR`, the legacy flat YAML
keys, and the existing plugin, wrapper and sync environment contracts retain
their roles. In particular, the review wrapper still reads the flat persona
config with its existing precedence and does not parse `litellm.yaml`. The
plugin keeps that flat config in local mode; in LiteLLM mode it reads the
effective budget view through `memory compose --budgets-json` and uses the
conservative fallback only when the CLI cannot answer. See
[A14](efficiency.md).

`litellm.yaml` rejects malformed YAML, duplicate keys, unknown sections/keys,
and invalid effective values. Errors name the known section or field and
expected format; they do not echo supplied YAML, environment values, paths,
unknown keys, or credential references. Unrelated environment variables and
legacy flat keys outside the budget view are ignored by this loader and still
available to their existing consumers. Missing, unreadable, or malformed
legacy files contribute no budget values to this view. Legacy values outside
the typed schema do not override the typed defaults and remain untouched for
the consumers of the flat file.

## Fields and defaults

| Field | Default | Accepted values |
| --- | --- | --- |
| `memory.backend`, `skills.backend` | `local` (each) | `local`, `litellm`; independent choices |
| `memory.scope` | `user` | `user`, `team`; actual authorization remains server-side |
| `memory.conflict_strategy` | `immutable_events` | Immutable learning events plus deterministic consolidation; see [A04 conflict behavior](memory.md#conflict-and-failure-behavior). |
| `litellm.base_url` | unset | Proxy origin: HTTPS or loopback HTTP; no userinfo, API path, query or fragment |
| `litellm.storage_key_ref`, `litellm.model_key_ref` | unset (each) | Separate role-specific `env:` references; see below |
| `litellm.connect_timeout_seconds` | `5` | Number, `0.1`–`60` |
| `litellm.read_timeout_seconds` | `30` | Number, `0.1`–`120`; socket-level, not a total-duration bound |
| `litellm.deadline_seconds` | `60` | Number, `1`–`3600`; one monotonic deadline per logical request including retries; expiry raises non-retryable `ErrorKind.DEADLINE` |
| `litellm.max_retries` | `2` | Integer, `0`–`5`; extra attempts, excluding the first |
| `litellm.backoff_initial_seconds`, `litellm.backoff_max_seconds` | `0.5`, `5` | Numbers, `0`–`60`, initial ≤ maximum |
| `litellm.offline` | `fail` | `fail`, `read_cache`; no offline writes or local failover implied |
| `litellm.cache_ttl_seconds` | `300` with LiteLLM memory; `0` otherwise | Integer, `0`–`86400`; `0` disables session snapshots, and `read_cache` requires a positive TTL |
| `identity.personas`, `identity.projects` | `{}` (each) | Local persona → remote persona label; logical project slug → local persona name. Keys and values are 1–128 ASCII letters/digits/`.`/`_`/`-`, start with a letter/digit, and are never absolute or relative paths. These are labels, not grants. |
| `budgets.context_budget_chars` | `3000` | Integer, `1`–`100000` characters |
| `budgets.context_budget_tokens` | `1500` | Integer, `1`–`16000`; LiteLLM recall uses a conservative UTF-8 byte ceiling without a model tokenizer |
| `budgets.review_threshold`, `budgets.max_conversation_buffer` | `5`, `50` local; `10`, `50` LiteLLM | Integers, `0`–`10000` |
| `budgets.min_interval_ms` | `180000` | Integer, `0`–`86400000` |
| `budgets.max_reviews_per_day` | `60` local; `20` LiteLLM | Integer, `0`–`10000` |
| `budgets.max_reviews_per_day_per_project` | `0` (off) local; `10` LiteLLM | Integer, `0`–`10000`; per UTC day from the local ledger, capped by the global budget |
| `budgets.max_concurrent_reviews` | `0` (off) local; `1` LiteLLM | Integer, `0`–`32`; atomic local slot directories |
| `budgets.review_timeout_ms` | `1800000` | Integer, `60000`–`86400000`; stale parallel-slot reclaim |
| `budgets.max_review_tokens` | `6000` | Integer, `1`–`16000`; enforced as a `× 4` UTF-8 byte ceiling on the review prompt |
| `budgets.max_record_tokens` | `1500` | Integer, `1`–`16000`; central memory record text ceiling as `× 4` UTF-8 bytes; oversized input is rejected |
| `budgets.max_skill_changes_per_review` | `1` | Integer, `0`–`1`, matching the current reviewer limit |
| `decisions.enabled` | `false` | Boolean; opt-in advisory Decisions/System One client |
| `decisions.model` | unset | Proxy model alias, 1–200 printable ASCII characters; no alias is hardcoded |
| `decisions.base_url` | unset (inherits `litellm.base_url`) | HTTPS or loopback HTTP origin, same validation as `litellm.base_url` |
| `decisions.key_ref` | unset (inherits `litellm.model_key_ref`) | Inference-role `env:` reference; accepts the model-key prefix or `AUTOLEARN_INFERENCE_KEY...`; storage/admin/master/ref references are rejected |
| `decisions.timeout_seconds` | `10` | Number, `0.1`–`120` |
| `decisions.max_questions` | `4` | Integer, `1`–`128` |
| `decisions.context_budget_tokens` | `4000` | Integer, `1`–`65536`; conservative compact-JSON UTF-8 byte ceiling |
| `decisions.question_budget_tokens` | `1000` | Integer, `1`–`32768`; must not exceed the context budget |
| `decisions.max_calls_per_run` | `1` | Integer, `0`–`100` |
| `decisions.max_calls_per_day` | `20` | Integer, `0`–`10000`; persisted locally |

For example:

```yaml
memory: {backend: local, scope: user, conflict_strategy: immutable_events}
skills: {backend: local}
litellm:
  base_url: https://proxy.example
  storage_key_ref: env:AUTOLEARN_LITELLM_STORAGE_KEY
  model_key_ref: env:AUTOLEARN_LITELLM_MODEL_KEY
identity:
  personas: {default: personal}
  projects: {my-project: default}
budgets:
  context_budget_chars: 3000
decisions:
  enabled: false
  model: example-alias
  key_ref: env:AUTOLEARN_INFERENCE_KEY
```

Inject two distinct, least-privilege virtual keys through the environment used
by the relevant client: one for storage routes, one for allowed model aliases.
Each environment name must match its role prefix shown above; suffixes like
`_WORK` are supported. `ADMIN`, `MASTER`, and `REF` name components are rejected.
Never put raw credentials in YAML or in `*_KEY_REF` overrides. The parser
cannot identify an admin credential renamed into an allowed variable; scoped
key provisioning is required. `SecretRef.resolve()` reads only the named
variable and returns a redacted credential wrapper or `None` if unset or
unusable. It does not read unrelated/master/provider variables. Resolve only
the required role at the point of use and keep the credential out of reviewer
subprocess environments, tracebacks, logs and serialized config.

The opt-in `decisions` section uses only the inference role. It defaults to
`litellm.base_url` and `litellm.model_key_ref`, or accepts its own origin and
inference-key reference; it never accepts the storage key. See
[A12 optional decisions](decisions.md) for the route contract, budgets, advisory
integration and fallback behavior.

Skill approval belongs to the isolated A09 auto-approver, with its own admin
key. The agent configuration has no approval setting and receives no admin
key.

## Storage interfaces and remaining direct paths

`skills/autolearn/scripts/storage.py` defines independent `MemoryBackend` and
`SkillsBackend` interfaces. The local memory adapter is the existing
`MemoryRegistry` (`memories.jsonl`, including profile entries), with its
existing record format and lazy legacy read. The skill adapter covers
`SKILL.md`, archive moves and `.usage.json`. CLI commands still own Markdown
templates and patching, discovery links, wiki/provenance and usage counters.

- `autolearn memory`, `user` and `retention` use the selected Memory backend.
  `memory compose` writes local Markdown or emits [LiteLLM recall](recall.md)
  on stdout, depending on the backend. `topics scan` requires local memory.
  `autolearn skill` and `curator status` require the selected Skills backend;
  the CLI Inspector and `curator run` require both to be local. These checks
  happen before store initialization. A selected `litellm` backend without a
  usable storage key or proxy URL reports “not configured”. The model key is
  never a substitute.
- The standalone composer, retention, topic scanner and Inspector still
  open local files directly. Inspector actions and usage reads also use
  direct paths internally. Context Markdown, topic candidate files and
  Inspector-derived views are local artifacts.
- The curator's usage repair, promotion/pruning, standalone falsification,
  wiki backfill and discovery bookkeeping still touch the local skill tree.
  The reviewer uses the existing CLI for ordinary memory/skill operations
  but can edit wiki/rules directly. The plugin/wrapper retain flat config
  and local store bootstrap, rendered-context and observation paths.
- Legacy encrypted sync (`sync.yaml`) still has separate credentials and
  reads/writes the local persona snapshot directly. It is not a fallback for
  a selected LiteLLM backend. These paths need an ownership/cutover decision
  before remote storage can be enabled.

## A03 transport handoff

The [A03 transport](transport.md) consumes these settings directly. It can be
used explicitly by a Python caller, but selecting a backend still does not
instantiate it. Gate activation on proven deployment permissions and the
separate storage/legacy-sync ownership decision. A04 owns event persistence
and consolidation; A09 owns the isolated approval service.

The [A14 efficiency document](efficiency.md) lists how these values are
enforced in the plugins and transport, including the LiteLLM starting values
and the local review ledger that is deliberately excluded from encrypted sync.
