/**
 * Autolearn Plugin — shared core for all harness adapters.
 *
 * All harness-independent logic lives here: store management, config,
 * redaction, memory composition, sync, the review wrapper script, review
 * formatting, throttles, and detached subprocess spawning. The enforced
 * methodology (review every N user messages, idle + exit reviews, one
 * skill change per review, multi-layer throttle) is defined HERE so every
 * harness adapter gets identical behavior.
 *
 * Consumers (shells — each ~300 lines of harness-specific event plumbing):
 *   plugin/autolearn.js     — OpenCode v1 shell (function default export)
 *   plugin/autolearn-v2.js  — OpenCode v2 shell (plain-object plugin)
 *   plugin/autolearn-pi.ts  — pi shell (ExtensionAPI)
 *
 * No imports outside Node/Bun builtins so the module resolves under both
 * plugin loaders without a package.json or node_modules.
 *
 * Environment variables:
 *   AUTOLEARN_HOME     - Base directory (default: ~/.autolearn)
 *   AUTOLEARN_DISABLED - Set to "1" to disable
 *   AUTOLEARN_DEBUG    - Set to "1" for debug logging
 */

import {
  appendFileSync,
  chmodSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  renameSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "fs"
import { execFile, spawn as nodeSpawn } from "child_process"
import { createHash } from "node:crypto"
import { homedir } from "os"
import { dirname, join } from "path"

export const AL_HOME = process.env.AUTOLEARN_HOME || join(homedir(), ".autolearn")
export const PERSONAS_DIR = join(AL_HOME, "personas")
export const DEFAULT_PERSONA_DIR = join(PERSONAS_DIR, "default")
export const CONFIG_FILE = join(DEFAULT_PERSONA_DIR, "config.yaml")
export const MEMORY_FILE = join(DEFAULT_PERSONA_DIR, "memory.context.md")
export const LEGACY_MEMORY_FILE = join(DEFAULT_PERSONA_DIR, "memory.md")
export const USER_FILE = join(DEFAULT_PERSONA_DIR, "user-profile.md")
export const OBS_FILE = join(DEFAULT_PERSONA_DIR, "observations.jsonl")
export const BIN_DIR = join(DEFAULT_PERSONA_DIR, "bin")
export const REVIEWS_DIR = join(DEFAULT_PERSONA_DIR, "reviews")
export const SKILLS_DIR = join(DEFAULT_PERSONA_DIR, "skills")
export const ARCHIVE_DIR = join(SKILLS_DIR, ".archive")
export const WRAPPER_SCRIPT = join(BIN_DIR, "review-runner.sh")
// Activity-coupled curator trigger (issue #23). The state file is written by
// the Python CLI (`curator run` saves last_run on EVERY run, including
// no-transition runs); the JS side only reads it.
export const CURATOR_STATE_FILE = join(DEFAULT_PERSONA_DIR, ".curator_state.json")
// Machine-wide (like THROTTLE_FILE): written at spawn time so a curator run
// that dies before saving state cannot trigger a retry storm on every
// subsequent review.
export const CURATOR_COOLDOWN_FILE = join(AL_HOME, ".curator_cooldown")
export const CURATOR_COOLDOWN_MS = 3600000 // 1h
export const SYNC_CONFIG_FILE = join(AL_HOME, "sync.yaml")
export const SALT_FILE = join(AL_HOME, ".encryption_salt")
// Skills consolidated into a single `autolearn` skill (scripts/ moved from
// autolearn-reviewer). Resolve the new path, fall back to the legacy one for
// installs that predate the consolidation.
function resolveCli() {
  const fresh = join(homedir(), ".agents", "skills", "autolearn", "scripts", "autolearn.py")
  try { if (existsSync(fresh)) return fresh } catch {}
  return join(homedir(), ".agents", "skills", "autolearn-reviewer", "scripts", "autolearn.py")
}
export const AUTOLEARN_CLI = resolveCli()
export const THRESHOLD_DEFAULT = 5 // in USER messages (exchanges), not assistant turns
export const STALE_DAYS_DEFAULT = 30
export const IDLE_COOLDOWN_MS = 300000
export const MIN_INTERVAL_DEFAULT_MS = 180000 // 3 min between review starts, global (serializes bursts; dedupe handles same-content)
export const MAX_REVIEWS_PER_DAY_DEFAULT = 60 // hard ceiling across all projects (~2.5/hr sustained)
export const REVIEW_TIMEOUT_DEFAULT_MS = 1800000 // 30 min: stale parallel-review slot
export const REVIEW_LEDGER_FILE = join(AL_HOME, ".review_ledger.jsonl")
export const REVIEW_SLOT_DIR = join(AL_HOME, ".review_slot")
// Conservative LiteLLM-mode starting values (A14). They only apply when the
// remote budgets cannot be read; a readable LiteLLM config always wins.
export const LITELLM_BUDGET_DEFAULTS = Object.freeze({
  review_threshold: 10,
  max_reviews_per_day: 20,
  max_reviews_per_day_per_project: 10,
  max_concurrent_reviews: 1,
  max_review_tokens: 6000,
  max_record_tokens: 1500,
})
export const REVIEW_HEADING = "# Autolearn Review"
export const DEBUG = process.env.AUTOLEARN_DEBUG === "1"
export const DBG_FILE = join(AL_HOME, "debug.log")

export function dbg(...args) {
  if (!DEBUG) return
  const msg = args.map(a => typeof a === "string" ? a : JSON.stringify(a)).join(" ")
  try { appendFileSync(DBG_FILE, `[${new Date().toISOString()}] ${msg}\n`) } catch {}
}

// @spec CM-TC-006
export const SECRET_RE =
  /(api[_-]?key|token|secret|password|authorization|credentials?|auth)(["\s:=]+)([A-Za-z]+\s+)?([A-Za-z0-9_\-/.+=]{8,})/gi

// @spec CM-TC-006
export function redact(str) {
  if (!str) return str
  return str.replace(SECRET_RE, "$1$2$3[REDACTED]")
}

// @spec KS-MEM-001 (ensures directory tree exists before any operation)
export function ensureStore({ localMemory = true } = {}) {
  if (localMemory) migrateToPersonas()
  mkdirSync(DEFAULT_PERSONA_DIR, { recursive: true })
  mkdirSync(BIN_DIR, { recursive: true })
  mkdirSync(SKILLS_DIR, { recursive: true })
  mkdirSync(ARCHIVE_DIR, { recursive: true })
  mkdirSync(REVIEWS_DIR, { recursive: true })
  if (localMemory && !existsSync(MEMORY_FILE)) {
    writeFileSync(MEMORY_FILE, "# Autolearn Memory\n\n<!-- Managed by autolearn. -->\n\n")
  }
  if (localMemory && !existsSync(USER_FILE)) {
    writeFileSync(USER_FILE, "# User Profile\n\n<!-- Managed by autolearn. -->\n\n")
  }
  if (!existsSync(CONFIG_FILE)) {
    writeFileSync(CONFIG_FILE, `review_threshold: ${THRESHOLD_DEFAULT}\nsession_review_on_idle: true\nmax_conversation_buffer: 50\nmin_interval_ms: ${MIN_INTERVAL_DEFAULT_MS}\ncurator_interval_days: 7\nstale_after_days: 30\narchive_after_days: 90\n`)
  }
  ensureWrapper()
}

// Phase 3 migration: move flat ~/.autolearn/ files to personas/default/
function migrateToPersonas() {
  if (existsSync(PERSONAS_DIR)) return
  const flatFiles = ["memory.md", "user-profile.md", "config.yaml", "observations.jsonl", "strengths.json", ".curator_state.json"]
  const hasFlat = flatFiles.some(f => { try { return existsSync(join(AL_HOME, f)) } catch { return false } })
  const hasSkills = existsSync(join(AL_HOME, "skills"))
  if (!hasFlat && !hasSkills) return

  mkdirSync(DEFAULT_PERSONA_DIR, { recursive: true })
  for (const f of flatFiles) {
    const src = join(AL_HOME, f)
    try {
      if (existsSync(src) && !statSync(src).isDirectory()) {
        renameSync(src, join(DEFAULT_PERSONA_DIR, f))
      }
    } catch {}
  }
  for (const d of ["skills", "reviews", "bin"]) {
    const srcDir = join(AL_HOME, d)
    try {
      if (existsSync(srcDir) && statSync(srcDir).isDirectory() && !existsSync(join(DEFAULT_PERSONA_DIR, d))) {
        renameSync(srcDir, join(DEFAULT_PERSONA_DIR, d))
      }
    } catch {}
  }
  dbg("MIGRATED flat layout to", DEFAULT_PERSONA_DIR)
}

// @spec SYNC-PROTO-012, SYNC-PROTO-013
export function syncBackground(command) {
  if (!process.env.AUTOLEARN_SYNC_API_KEY) return
  if (!existsSync(SYNC_CONFIG_FILE)) return
  if (!existsSync(SALT_FILE)) return
  if (!existsSync(AUTOLEARN_CLI)) return

  // Honor sync_on_start / sync_after_review config flags
  try {
    const syncYaml = readFileSync(SYNC_CONFIG_FILE, "utf-8")
    if (command === "pull" && /sync_on_start:\s*false/.test(syncYaml)) return
    if (command === "push" && /sync_after_review:\s*false/.test(syncYaml)) return
  } catch {}

  try {
    spawnDetached(["uv", "run", AUTOLEARN_CLI, "sync", command], { cwd: process.cwd() })
    dbg(`SYNC ${command} spawned in background`)
  } catch (err) {
    dbg(`SYNC ${command} failed to spawn:`, err.message)
  }
}

// Detached subprocess spawn that works under both OpenCode v1 (Bun runtime)
// and v2 (Bun-implemented Node compat). Bun.spawn is preferred where
// available to preserve v1 behavior exactly; child_process elsewhere.
// Pass { unref: true } for fire-and-forget children that must not keep the
// host's event loop alive (e.g. memory compose).
export function spawnDetached(cmd, opts = {}) {
  const { unref, ...spawnOpts } = opts
  if (typeof Bun !== "undefined" && typeof Bun.spawn === "function") {
    const proc = Bun.spawn(cmd, {
      stdout: "ignore",
      stderr: "ignore",
      stdin: "ignore",
      detached: true,
      ...spawnOpts,
      env: spawnOpts.env || { ...process.env },
    })
    try { unref ? proc.unref() : proc.ref() } catch {}
    return proc
  }
  const proc = nodeSpawn(cmd[0], cmd.slice(1), {
    stdio: "ignore",
    detached: true,
    ...spawnOpts,
    env: spawnOpts.env || { ...process.env },
  })
  try { proc.unref() } catch {}
  return proc
}

// Windows shim: the review wrapper is a POSIX sh script, which Bun.spawn
// cannot execute directly on win32. Run it via Git Bash instead.
function findGitBash() {
  const candidates = [
    process.env.OPENCODE_GIT_BASH_PATH,
    "C:/Program Files/Git/bin/bash.exe",
    "C:/Program Files (x86)/Git/bin/bash.exe",
  ].filter(Boolean)
  for (const c of candidates) {
    try { if (existsSync(c)) return c } catch {}
  }
  return "bash"
}

// The wrapper is a POSIX sh script; win32 cannot exec it directly, so route
// it through Git Bash. Returns the argv to spawn for the given platform.
export function wrapperCommand(args, platform = process.platform) {
  return platform === "win32" ? [findGitBash(), WRAPPER_SCRIPT, ...args] : [WRAPPER_SCRIPT, ...args]
}

// The wrapper is harness-aware: it runs the review under the binary named by
// AUTOLEARN_HARNESS_BIN (set by each shell: v1 pins `opencode`, v2 pins
// `opencode2`, the pi shell pins `pi`), falling back to
// AUTOLEARN_OPENCODE_BIN (legacy name, still honored), then to detection.
// pi runs reviews as one-shot print-mode processes with --no-session, so no
// session cleanup is needed; opencode keeps the run/delete dance (v2 via the
// HTTP API, which has no `session delete` CLI subcommand).
const WRAPPER_CONTENT = `#!/bin/sh
# Autolearn review runner - runs an opencode review, deletes the session,
# then pushes the updated store via sync (if configured).
# Works with OpenCode v1 (opencode) and v2 beta (opencode2).
# Args: $1 = path to the review markdown file (streamed to the harness on
# stdin); remaining args pass through to \`<binary> run --format json\`.
#
# Wrapper-side throttle (defense in depth): plugin instances already in
# memory predate the in-plugin throttle and keep calling this script, so
# gate HERE as well. Three gates, keyed on wrapper-owned state that is
# independent of the plugin's .last_review_lock (so the two layers never
# cancel each other out):
#   1. one review executing at a time (atomic mkdir claim)
#   2. min_interval_ms between review STARTS (default 30m, config-overridable)
#   3. an identical conversation section never runs twice
# ensureWrapper() rewrites this file on every plugin load, so a manual triage
# edit to the wrapper no longer silently reverts (2026-09-04: the un-gated
# wrapper was restored by a fresh plugin load mid-incident and the fleet
# respawned).
AL="\${AUTOLEARN_HOME:-\$HOME/.autolearn}"
GATE="\$AL/.review_gate"
LOCK="\$AL/.last_wrapper_review"
# Optional parallel-review slot claimed by the plugin (A14). The plugin owns
# the claim; the wrapper only removes it so a completed review frees capacity.
SLOT="\${AUTOLEARN_REVIEW_SLOT:-}"
if [ -n "\$SLOT" ]; then
  trap 'rmdir "\$SLOT" 2>/dev/null || true' EXIT INT TERM
fi
# Default 3 min: serialize bursts machine-wide without starving cadence.
# (The in-plugin dedupe gate handles the same-conversation case.)
MIN_INTERVAL_MS=180000
CFG="\$AL/personas/default/config.yaml"
if [ -f "\$CFG" ]; then
  MI=\$(sed -n 's/^min_interval_ms:[[:space:]]*//p' "\$CFG" | head -1 | tr -d '[:space:]')
  case "\$MI" in ''|*[!0-9]*) ;; *) MIN_INTERVAL="\$MI" ;; esac
fi
# Convert ms -> seconds for the shell arithmetic.
MIN_INTERVAL_S=\$(( MIN_INTERVAL / 1000 ))
NOW=\$(date +%s)
# ---- Curator mode (activity-coupled trigger, issue #23) ----
# Invoked as: review-runner.sh --curator
# MUST run before the review gates below: it has its OWN single-flight gate
# and never touches GATE/LOCK, so a curator run neither consumes a review
# interval nor serializes against reviews. Stale reclaim is 1h (a
# consolidation session can legitimately run long) vs the review gate's 15m.
if [ "\$1" = "--curator" ]; then
  CGATE="\$AL/.curator_gate"
  if ! mkdir "\$CGATE" 2>/dev/null; then
    CGAGE=\$(cat "\$CGATE/ts" 2>/dev/null || echo 0)
    case "\$CGAGE" in ''|*[!0-9]*) CGAGE=0 ;; esac
    if [ \$((NOW - CGAGE)) -gt 3600 ]; then
      rm -rf "\$CGATE"
      mkdir "\$CGATE" 2>/dev/null || exit 0
    else
      exit 0
    fi
  fi
  printf '%s\\n' "\$NOW" > "\$CGATE/ts" 2>/dev/null
  trap 'rm -rf "\$CGATE" 2>/dev/null' EXIT
  OC="\${AUTOLEARN_HARNESS_BIN:-\${AUTOLEARN_OPENCODE_BIN:-}}"
  if [ -z "\$OC" ]; then
    if command -v pi >/dev/null 2>&1; then OC=pi
    elif command -v opencode2 >/dev/null 2>&1; then OC=opencode2
    else OC=opencode; fi
  fi
  CPROMPT="Load the autolearn skill and follow references/curator.md to run the curator."
  if [ "\$(basename "\$OC")" = "pi" ]; then
    printf '%s' "\$CPROMPT" | "\$OC" -p --no-session -na >/dev/null 2>&1
  else
    COUT=\$(mktemp "\${TMPDIR:-/tmp}/alcurator.XXXXXX")
    "\$OC" run --format json --agent autolearn-reviewer "\$CPROMPT" > "\$COUT" 2>/dev/null
    CSID=\$(sed -n 's/.*"sessionID"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p' "\$COUT" | head -1)
    rm -f "\$COUT"
    if [ -n "\$CSID" ]; then
      case "\$(basename "\$OC")" in
        opencode2) "\$OC" api delete "/api/session/\$CSID" >/dev/null 2>&1 ;;
        *)         "\$OC" session delete "\$CSID" >/dev/null 2>&1 ;;
      esac
    fi
  fi
  # Same aftercare as the review path: push post-curator state when sync is
  # configured; stay silent otherwise.
  AL_CLI="\$HOME/.agents/skills/autolearn/scripts/autolearn.py"
  [ -f "\$AL_CLI" ] || AL_CLI="\$HOME/.agents/skills/autolearn-reviewer/scripts/autolearn.py"
  if [ -n "\${AUTOLEARN_SYNC_API_KEY}" ] && [ -f "\${HOME}/.autolearn/.encryption_salt" ] && [ -f "\$AL_CLI" ]; then
    uv run "\$AL_CLI" sync push >/dev/null 2>&1
  fi
  exit 0
fi
# $1 is the review markdown PATH (not its content): the file is streamed to
# the harness on stdin, keeping the command line small. Windows caps a
# process command line at 32,767 chars; content-as-argv broke reviews over
# ~32 KB with ENAMETOOLONG (issue #21).
REVIEW_FILE="\$1"
shift
# Gate 3 first (cheap, no state change): identical conversation → skip.
CONV=\$(sed -n '/## Conversation/,\$p' "\$REVIEW_FILE" 2>/dev/null)
HASH=""
if [ -n "\$CONV" ]; then
  HASH=\$(printf '%s' "\$CONV" | md5 -q 2>/dev/null || printf '%s' "\$CONV" | md5sum | cut -d' ' -f1)
  OLDHASH=\$(cut -d: -f2 "\$LOCK" 2>/dev/null)
  if [ -n "\$HASH" ] && [ -n "\$OLDHASH" ] && [ "\$HASH" = "\$OLDHASH" ]; then
    exit 0
  fi
fi
# Gate 2: start-to-start spacing (seconds).
LAST=\$(cut -d: -f1 "\$LOCK" 2>/dev/null)
case "\$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
if [ \$(( NOW - LAST )) -lt "\$MIN_INTERVAL_S" ]; then
  exit 0
fi
# Gate 1: atomic claim. Losers exit; a gate older than 15 min is stale
# (crashed run) and gets reclaimed.
if ! mkdir "\$GATE" 2>/dev/null; then
  GAGE=\$(cat "\$GATE/ts" 2>/dev/null || echo 0)
  case "\$GAGE" in ''|*[!0-9]*) GAGE=0 ;; esac
  if [ \$((NOW - GAGE)) -gt 900 ]; then
    rm -rf "\$GATE"
    mkdir "\$GATE" 2>/dev/null || exit 0
  else
    exit 0
  fi
fi
printf '%s\\n' "\$NOW" > "\$GATE/ts" 2>/dev/null
trap 'rm -rf "\$GATE" 2>/dev/null; if [ -n "\$SLOT" ]; then rmdir "\$SLOT" 2>/dev/null || true; fi' EXIT
# Record start BEFORE running so a killed review still consumes the interval
# (fail-safe: a broken binary must not cause an endless retry loop).
printf '%s:%s\\n' "\$NOW" "\$HASH" > "\$LOCK" 2>/dev/null
OC="\${AUTOLEARN_HARNESS_BIN:-\${AUTOLEARN_OPENCODE_BIN:-}}"
if [ -z "\$OC" ]; then
  if command -v pi >/dev/null 2>&1; then OC=pi
  elif command -v opencode2 >/dev/null 2>&1; then OC=opencode2
  else OC=opencode; fi
fi
# pi branch: one-shot print-mode review, ephemeral (--no-session),
# project-local resources ignored (-na), review md piped on stdin.
if [ "\$(basename "\$OC")" = "pi" ]; then
  "\$OC" -p --no-session -na < "\$REVIEW_FILE" >/dev/null 2>&1
  AL_CLI="\$HOME/.agents/skills/autolearn/scripts/autolearn.py"
  [ -f "\$AL_CLI" ] || AL_CLI="\$HOME/.agents/skills/autolearn-reviewer/scripts/autolearn.py"
  if [ -n "\${AUTOLEARN_SYNC_API_KEY:-}" ] && [ -f "\${HOME}/.autolearn/.encryption_salt" ] && [ -f "\$AL_CLI" ]; then
    uv run "\$AL_CLI" sync push >/dev/null 2>&1
  fi
  exit 0
fi
OUT=\$(mktemp "\${TMPDIR:-/tmp}/alreview.XXXXXX")
"\$OC" run --format json "\$@" < "\$REVIEW_FILE" > "\$OUT" 2>/dev/null
# BRE backslashes below are DOUBLED (\\\\, \\1) because this script lives
# inside a JS template literal — single backslashes get eaten by the escape
# evaluation (\\( -> ( , \\1 -> 0x01 control char under Bun) and the sed
# silently extracts nothing (issue #15).
# Output contract (verified against opencode v1.0.142..v1.18.31 and v2.0.3):
# both binaries emit "run --format json" as JSONL with a top-level
# "sessionID" on every line, so line-by-line sed extraction is safe.
SID=\$(sed -n 's/.*"sessionID"[[:space:]]*:[[:space:]]*"\\([^"]*\\)".*/\\1/p' "\$OUT" | head -1)
rm -f "\$OUT"
if [ -n "\$SID" ]; then
  case "\$(basename "\$OC")" in
    opencode2) "\$OC" api delete "/api/session/\$SID" >/dev/null 2>&1 ;;
    *)         "\$OC" session delete "\$SID" >/dev/null 2>&1 ;;
  esac
fi
# Push after review completes so reviewer-written changes are included.
# Stays silent when sync isn't configured (no API key or no salt).
AL_CLI="\$HOME/.agents/skills/autolearn/scripts/autolearn.py"
[ -f "\$AL_CLI" ] || AL_CLI="\$HOME/.agents/skills/autolearn-reviewer/scripts/autolearn.py"
if [ -n "\${AUTOLEARN_SYNC_API_KEY}" ] && [ -f "\$HOME/.autolearn/.encryption_salt" ] && [ -f "\$AL_CLI" ]; then
  uv run "\$AL_CLI" sync push >/dev/null 2>&1
fi
`

function ensureWrapper() {
  try {
    // The wrapper is the last line of defense for plugin instances still in
    // memory from before an upgrade (their OLD ensureWrapper would otherwise
    // restore an un-gated wrapper — observed 2026-09-04). Keeping the file
    // read-only between updates makes stale instances' writes fail silently
    // while fresh code chmods, writes, and re-locks it.
    try { chmodSync(WRAPPER_SCRIPT, 0o644) } catch {}
    writeFileSync(WRAPPER_SCRIPT, WRAPPER_CONTENT)
    chmodSync(WRAPPER_SCRIPT, 0o544) // r-x: executable, NOT writable
  } catch (err) {
    dbg("ensureWrapper failed:", err.message)
  }
}

export function parseConfig() {
  try {
    const content = readFileSync(CONFIG_FILE, "utf-8")
    const config = {}
    for (const line of content.split("\n")) {
      const match = line.match(/^(\w+):\s*(.+)/)
      if (match) {
        const [, key, raw] = match
        const val = raw.trim()
        config[key] = val === "true" ? true : val === "false" ? false : isNaN(val) ? val : Number(val)
      }
    }
    return config
  } catch {
    return { review_threshold: THRESHOLD_DEFAULT, session_review_on_idle: true, max_conversation_buffer: 50 }
  }
}

export function truncate(text, maxLen) {
  if (!text || text.length <= maxLen) return text || ""
  return text.slice(0, maxLen - 3) + "..."
}

// URL/path shapes that must not reach the audit log. The Python side owns the
// canonical sanitizer (privacy.py); this is the local, dependency-free mirror
// for journal entries that never leave the machine.
const AUDIT_URL_RE = /\b(?:[a-z][a-z\d+.-]*:\/\/|(?:mailto|data|file|tel):|www\.)[^\s<>"'`]+/gi
const AUDIT_PATH_RE = /(?<![\w])(?:[a-z]:[\\/]|\\\\|\/|~[\\/]|\.{1,2}[\\/])[^\s<>"'`]+|(?<![\w])[a-z0-9_.-]+[\\/][a-z0-9_.\\/~-]+/gi

export function sanitizeAudit(value) {
  if (typeof value !== "string") return value
  return redact(value).replace(AUDIT_URL_RE, "[URL]").replace(AUDIT_PATH_RE, "[PATH]")
}

/** Truncate to a UTF-8 byte budget without splitting a code point. */
export function truncateUtf8(text, maxBytes, { fromEnd = false, notice = "" } = {}) {
  const source = text || ""
  if (!Number.isFinite(maxBytes)) return source
  if (maxBytes <= 0) return notice.slice(0, 0)
  if (Buffer.byteLength(source, "utf8") <= maxBytes) return source
  const noticeBytes = Buffer.byteLength(notice, "utf8")
  const budget = Math.max(0, maxBytes - noticeBytes)
  const raw = Buffer.from(source, "utf8")
  const slice = fromEnd ? raw.subarray(raw.length - budget) : raw.subarray(0, budget)
  let cut = slice.toString("utf8")
  if (cut.includes("\uFFFD")) cut = cut.replace(/^\uFFFD+|\uFFFD+$/g, "")
  return fromEnd ? notice + cut : cut + notice
}

export const REVIEW_TRUNCATION_NOTICE = "[older turns omitted to meet the review byte budget]\n\n"

/**
 * Bound a review prompt by UTF-8 bytes while keeping the durable header and
 * instructions and the newest conversation turns. Returns { text, truncated }.
 */
export function truncateReview(reviewMd, maxBytes) {
  if (!Number.isFinite(maxBytes) || maxBytes <= 0) return { text: reviewMd, truncated: false }
  if (Buffer.byteLength(reviewMd, "utf8") <= maxBytes) return { text: reviewMd, truncated: false }
  const marker = "## Conversation"
  const idx = reviewMd.indexOf(marker)
  const header = idx >= 0 ? reviewMd.slice(0, idx + marker.length) + "\n\n" : ""
  const body = idx >= 0 ? reviewMd.slice(idx + marker.length) : reviewMd
  const footer = "\n\n---\n\nTake action now.\n"
  const conversation = body.endsWith(footer) ? body.slice(0, -footer.length) : body
  const fixedBytes = Buffer.byteLength(header + footer + REVIEW_TRUNCATION_NOTICE, "utf8")
  if (fixedBytes > maxBytes) {
    return { text: truncateUtf8(header + footer, maxBytes, { notice: "" }), truncated: true }
  }
  const budget = maxBytes - fixedBytes
  const tail = truncateUtf8(conversation, budget, { fromEnd: true })
  return { text: header + REVIEW_TRUNCATION_NOTICE + tail.trimStart() + footer, truncated: true }
}

function composeSubprocess(args, { project, text } = {}) {
  return new Promise(resolve => {
    const child = execFile("uv", ["run", "--no-project", AUTOLEARN_CLI, "memory", "compose", ...args], {
      cwd: dirname(AUTOLEARN_CLI),
      env: project ? { ...process.env, AGENT_PROJECT_NAME: project } : process.env,
      timeout: 8000,
      maxBuffer: 96 * 1024,
    }, (error, stdout, stderr) => resolve({ ok: !error, stdout, stderr }))
    child.stdin?.on("error", () => {})
    child.stdin?.end(text)
  })
}

export async function memoryBackend() {
  if (process.env.AUTOLEARN_MEMORY_BACKEND === undefined && !existsSync(join(AL_HOME, "litellm.yaml"))) return "local"
  return composeSubprocess(["--backend-only"]).then(({ ok, stdout }) => {
    const backend = stdout.trim()
    return ok && (backend === "local" || backend === "litellm") ? backend : "unknown"
  })
}

/**
 * Resolve the effective review budgets.
 *
 * Local mode keeps the flat persona config exactly as before. LiteLLM mode
 * reads the typed budgets from config.py (including its conservative
 * defaults) through `memory compose --budgets-json`; the plugin never
 * re-implements the YAML precedence rules. If the CLI cannot answer, the
 * conservative LiteLLM starting values are used instead of the local ones.
 */
export async function loadBudgets() {
  const local = parseConfig()
  if (process.env.AUTOLEARN_MEMORY_BACKEND === undefined && !existsSync(join(AL_HOME, "litellm.yaml"))) {
    return { ...local, backend: "local" }
  }
  const { ok, stdout } = await composeSubprocess(["--budgets-json"])
  try {
    const data = JSON.parse(stdout)
    if (ok && data && data.budgets && typeof data.budgets === "object") {
      return { ...local, ...data.budgets, backend: data.backend, skills_backend: data.skills_backend }
    }
  } catch {}
  dbg("loadBudgets: CLI budgets unavailable, using conservative LiteLLM defaults")
  return { ...local, ...LITELLM_BUDGET_DEFAULTS, backend: "unknown" }
}

export async function recallContext({ project, session, text }) {
  const { ok, stdout, stderr } = await composeSubprocess(
    ["--session", session, "--context-stdin"], { project, text: text.slice(0, 8192) },
  )
  return {
    ok,
    text: ok ? stdout : "",
    stale: ok && stderr.includes("LiteLLM recall offline: using explicitly enabled stale cache."),
  }
}

export function recallProject(directory, configured) {
  if (configured !== undefined) {
    return typeof configured === "string" && /^[a-z0-9][a-z0-9_.-]{0,127}$/i.test(configured)
      && configured !== "global" ? configured : undefined
  }
  if (typeof directory === "string" && directory) {
    const digest = createHash("sha256").update(directory).digest("hex")
    return `location-${digest}`
  }
}

const managedInstructions = new Set(
  [MEMORY_FILE, LEGACY_MEMORY_FILE, join(AL_HOME, "memory.md"),
    join(homedir(), ".autolearn", "personas", "default", "memory.context.md"),
    join(homedir(), ".autolearn", "personas", "default", "memory.md"),
    join(homedir(), ".autolearn", "memory.md")]
    .flatMap(path => [path, path.replace(homedir(), "~")]),
)

// The host may already have loaded its config when setup removes the entry.
export function suppressLocalMemory(system) {
  for (const part of system) {
    if (typeof part.text !== "string") continue
    const sources = part.metadata?.experimental?.instructions ?? []
    for (const { key, text } of sources) {
      const path = key?.replace(/^file:(?:\/\/)?/, "")
      if (typeof text === "string" && text &&
          (managedInstructions.has(path) || text.trimStart().startsWith("# Autolearn Memory\n\n<!-- Managed by autolearn."))) {
        part.text = part.text.split(text).join("")
      }
    }
  }
}

export function createRecallHook({ backend, project, fetchContext = recallContext, sections: initialSections = null, persist = null }) {
  // The section map may be restored from a checkpoint after a service
  // restart (A13): a replayed compaction event with an equal sequence is then
  // ignored instead of resetting `started` and injecting a second copy.
  const sections = initialSections instanceof Map ? initialSections : new Map()
  const unavailable = "Autolearn: LiteLLM memory recall unavailable for this context section."
  function saveSections() {
    if (!persist) return
    try {
      const out = {}
      for (const [sid, state] of sections) out[sid] = typeof state?.sequence === "number" ? state.sequence : 0
      persist(out)
    } catch {}
  }
  function remember(session, state) {
    sections.delete(session)
    sections.set(session, state)
    if (sections.size > 1024) sections.delete(sections.keys().next().value)
  }
  return {
    endSection(sessionID, sequence) {
      const previous = sections.get(sessionID)
      if (typeof sequence === "number" && previous?.sequence >= sequence) return
      remember(sessionID, { sequence, started: false })
      saveSections()
    },
    forgetSession(sessionID) {
      sections.delete(sessionID)
      saveSections()
    },
    async context(event) {
      suppressLocalMemory(event.system)
      const session = event.sessionID
      if (!session || event.agent === "autolearn-reviewer") return
      const section = sections.get(session) ?? {}
      remember(session, section)
      if (section.started) return
      section.started = true

      let result
      if (backend === "litellm" && project && project !== "global") {
        const user = event.messages.findLast(message => message.role === "user")
        const content = typeof user?.content === "string" ? user.content :
          (Array.isArray(user?.content) ? user.content.find(part => part.type === "text")?.text : "")
        try {
          result = await fetchContext({ project, session, text: content || "" })
        } catch {}
      }
      if (sections.get(session) !== section) return
      if (!result?.ok) {
        console.warn(`[autolearn] ${unavailable}`)
        event.system.push({ type: "text", text: unavailable })
      } else if (result.text) {
        event.system.push({ type: "text", text: result.text })
      } else if (result.stale) {
        event.system.push({ type: "text", text: "Autolearn: explicitly enabled STALE CACHE contains no usable context." })
      }
    },
  }
}

// @spec MI-CMP-009, MI-CMP-010
export function injectInstructions({ localMemory = true } = {}) {
  try {
    const configRoot = !localMemory && process.env.XDG_CONFIG_HOME || join(homedir(), ".config")
    const configPath = join(configRoot, "opencode", "opencode.json")
    if (!existsSync(configPath)) return
    const raw = readFileSync(configPath, "utf-8")
    const data = JSON.parse(raw)
    if (!data.instructions) data.instructions = []

    // Remove superseded memory instruction paths (flat-layout + persona memory.md).
    // Memory Insight loads the generated memory.context.md instead. Matches
    // both expanded absolute paths and literal-tilde forms.
    const oldMemoryFile = join(AL_HOME, "memory.md")
    const legacyForms = new Set([oldMemoryFile, LEGACY_MEMORY_FILE])
    try {
      legacyForms.add(join(homedir(), ".autolearn", "memory.md").replace(homedir(), "~"))
      legacyForms.add(LEGACY_MEMORY_FILE.replace(homedir(), "~"))
    } catch {}
    const obsolete = localMemory ? legacyForms : managedInstructions
    const hadSuperseded = data.instructions.some(p => obsolete.has(p))
    let changed = hadSuperseded
    if (hadSuperseded) {
      data.instructions = data.instructions.filter(p => !obsolete.has(p))
    }

    if (localMemory && !data.instructions.includes(MEMORY_FILE)) {
      data.instructions.push(MEMORY_FILE)
      changed = true
    }
    if (changed) {
      writeFileSync(configPath, JSON.stringify(data, null, 2) + "\n")
    }
  } catch (err) {
    dbg("injectInstructions failed:", err.message)
  }
}

// @spec MI-CMP-009 — regenerate memory.context.md (runs migration on first call)
export function composeContext() {
  try {
    spawnDetached(["uv", "run", AUTOLEARN_CLI, "memory", "compose"], { unref: true })
    dbg("memory compose spawned")
  } catch (err) {
    dbg("memory compose failed to spawn:", err.message)
  }
}

export const MAX_OBS_LINES = 1000

// @spec KS-OBS-001, KS-OBS-002, KS-OBS-003
export function logObs(obs) {
  for (const key of Object.keys(obs)) {
    if (typeof obs[key] === "string") obs[key] = sanitizeAudit(obs[key])
  }
  obs.timestamp = new Date().toISOString()
  try {
    // @spec KS-OBS-005
    appendFileSync(OBS_FILE, JSON.stringify(obs) + "\n")
    try { chmodSync(OBS_FILE, 0o600) } catch {}
    // @spec KS-OBS-004
    trimFile(OBS_FILE, MAX_OBS_LINES)
  } catch {
    // @spec KS-OBS-006
  }
}

// @spec KS-OBS-004
export function trimFile(filePath, maxLines) {
  try {
    const content = readFileSync(filePath, "utf-8")
    const lines = content.split("\n")
    if (lines.length <= maxLines) return
    const trimmed = lines.slice(-maxLines).join("\n")
    writeFileSync(filePath, trimmed)
    dbg("TRIMMED", filePath, "from", lines.length, "to", maxLines, "lines")
  } catch {}
}

// @spec CM-RS-006
export function formatReview(messages, meta = {}) {
  const { project = "unknown", trigger = "exit" } = meta
  let md = "# Autolearn Review\n\n"
  md += "## Context\n\n"
  md += `- Project: ${project}\n`
  md += `- Date: ${new Date().toISOString()}\n`
  md += `- Turns in this review: ${messages.length}\n`
  md += `- Trigger: ${trigger}\n\n`
  md += "## Instructions\n\n"
  md += "Review the conversation below for learning opportunities.\n"
  md += "Load the autolearn skill and follow references/reviewer.md for the\n"
  md += "full signal taxonomy and action protocol.\n\n"
  md += "Focus on:\n\n"
  md += "1. User corrections (style, approach, tools) — \"don't do X\", \"use Y instead\"\n"
  md += "2. User preferences AND declarative workflow specs — not just corrections.\n"
  md += "   The user may describe how they want something done without a mistake\n"
  md += "   being made first. Capture these too:\n"
  md += "   - \"they should be one post one week\" (cadence spec)\n"
  md += "   - \"we don't use global pip anywhere here\" (system-wide tool rule)\n"
  md += "   - \"LinkedIn should follow Bluesky schedule\" (sync rule)\n"
  md += "   - \"use PEP 723 inline metadata for Python scripts\" (convention)\n"
  md += "3. Workarounds or techniques that worked\n"
  md += "4. Skills that were wrong, incomplete, or outdated\n"
  md += "5. Repeated patterns worth capturing\n\n"
  md += "IMPORTANT: Preferences are not always corrections. Scan every user message\n"
  md += "for declarative specs (\"should be\", \"we use\", \"we don't\", \"I want\") even\n"
  md += "when no error occurred. Record general rules, not narrow instances.\n\n"
  md += "## Conversation\n\n"

  for (const msg of messages) {
    const label = msg.role === "user" ? "User" : "Assistant"
    md += `### ${label}\n\n${msg.content}\n\n`
  }

  md += "---\n\nTake action now.\n"
  return md
}

// @spec CM-RS-014
export function cleanStaleReviews(config) {
  try {
    const staleMs = (config.stale_after_days || STALE_DAYS_DEFAULT) * 86400000
    const now = Date.now()
    const files = []
    try {
      for (const f of readdirSync(REVIEWS_DIR)) {
        files.push(f)
      }
    } catch {
      return
    }
    for (const f of files) {
      if (!f.startsWith("review-")) continue
      const match = f.match(/review-(?:exit-)?(\d+)\.md/)
      if (!match) continue
      const fileTime = parseInt(match[1], 10)
      if (now - fileTime > staleMs) {
        try { unlinkSync(join(REVIEWS_DIR, f)); dbg("CLEANED STALE REVIEW", f) } catch {}
      }
    }
  } catch (err) {
    dbg("CLEAN STALE FAILED", err.message)
  }
}

/**
 * Cross-process review throttle: multiple plugin instances (one per OpenCode
 * project/directory) share one LLM provider budget, so a global lock file
 * gates spawns across all of them.
 *
 * Returns true when a spawn is allowed; when `commit` is true (default) it
 * also bumps the last-review timestamp so the NEXT allowed spawn is delayed
 * by min_interval_ms. Pass `commit: false` to PEEK without writing the lock —
 * the shells use this to speculate before clearing their buffer, while
 * `runReviewSubprocess` remains the single committing gate (a committing
 * pre-check would write the lock and the authoritative check would then
 * match its own hash and suppress the spawn — issue #14).
 * Three layers (checked in order, cheapest first):
 *   1. Content (all projects): a hash of the review's Conversation section;
 *      the identical conversation snapshot (e.g. the same idle moment seen
 *      by every instance of the same event stream) never reviews twice.
 *   2. Global spacing (all projects): min_interval_ms between any two
 *      reviews (default 3 min). Prevents the N-project parallel burst.
 *   3. Daily cap (all projects): max_reviews_per_day reviews per calendar
 *      day, counted from review file timestamps. Default 60 in local mode,
 *      20 in LiteLLM mode. Hard ceiling on provider spend even if other
 *      gates misbehave.
 *   4. Per-location daily cap (LiteLLM mode): a single project may not use
 *      more than max_reviews_per_day_per_project reviews per UTC day,
 *      counted from the local review ledger.
 */
export const THROTTLE_FILE = join(AL_HOME, ".last_review_lock")

// FNV-1a over the review text — fast, no deps, stable across runtimes.
export function contentHash(str) {
  let h = 0x811c9dc5
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i)
    h = Math.imul(h, 0x01000193)
  }
  return (h >>> 0).toString(16)
}

// --- Local review ledger -------------------------------------------------
// One metadata line per spawned review, used for per-location daily caps and
// slice accounting. It never contains conversation text: only counts, byte
// totals, a hashed location and a hashed session id. The file is local-only
// (see LOCAL_ONLY_FILES in autolearn.py) and never enters encrypted sync.

export function reviewLedgerDay(now = Date.now()) {
  return new Date(now).toISOString().slice(0, 10) // UTC day, documented in efficiency.md
}

export function locationDigest(location) {
  if (!location) return null
  return createHash("sha256").update(String(location)).digest("hex").slice(0, 16)
}

export function readReviewLedger({ file = REVIEW_LEDGER_FILE } = {}) {
  try {
    return readFileSync(file, "utf-8")
      .split("\n")
      .filter(Boolean)
      .map(line => { try { return JSON.parse(line) } catch { return null } })
      .filter(entry => entry && typeof entry === "object")
  } catch {
    return []
  }
}

export function appendReviewLedger(entry, { file = REVIEW_LEDGER_FILE, maxLines = 2000 } = {}) {
  try {
    mkdirSync(dirname(file), { recursive: true })
    appendFileSync(file, JSON.stringify(entry) + "\n")
    try { chmodSync(file, 0o600) } catch {}
    trimFile(file, maxLines)
  } catch {}
}

export function reviewLedgerCount({ day = reviewLedgerDay(), locationHash, project, file } = {}) {
  return readReviewLedger({ file }).filter(entry => {
    if (!entry || entry.day !== day) return false
    if (locationHash) return entry.location === locationHash
    if (project) return entry.project === project
    return false
  }).length
}

export function throttleCheck(reviewMd, commit = true, meta = {}) {
  // Hash the CONVERSATION section only, not the whole md: the Context header
  // (project name, timestamp) varies between plugin instances that observed
  // the same conversation, and those variants must still dedupe — that is
  // exactly the multi-project burst pattern this throttle exists to stop.
  const convIdx = reviewMd.indexOf("## Conversation")
  const dedupeKey = convIdx >= 0 ? reviewMd.slice(convIdx) : reviewMd

  let lastMs = 0
  let lastHash = ""
  try {
    const raw = readFileSync(THROTTLE_FILE, "utf-8")
    const [ms, hash] = raw.trim().split(":")
    lastMs = parseInt(ms, 10) || 0
    lastHash = hash || ""
  } catch {}

  if (contentHash(dedupeKey) === lastHash) {
    dbg("THROTTLED: identical review content already spawned")
    return false
  }

  const config = meta.config || parseConfig()
  const minInterval = config.min_interval_ms ?? MIN_INTERVAL_DEFAULT_MS
  const now = Date.now()
  const gap = now - lastMs
  if (gap < minInterval) {
    dbg("THROTTLED: global min_interval_ms", gap, "<", minInterval)
    return false
  }

  // Daily cap across all projects: reviews spawned today (file timestamps)
  // must not exceed max_reviews_per_day. Bounds worst-case provider spend
  // even if every other gate fails.
  const dailyCap = Number(config.max_reviews_per_day ?? MAX_REVIEWS_PER_DAY_DEFAULT) || 0
  if (dailyCap > 0) {
    const dayStart = new Date(); dayStart.setHours(0, 0, 0, 0)
    let today = 0
    try {
      for (const f of readdirSync(REVIEWS_DIR)) {
        const m = f.match(/review-(?:exit-)?(\d+)\.md/)
        if (m && parseInt(m[1], 10) >= dayStart.getTime()) today++
      }
    } catch {}
    if (today >= dailyCap) {
      dbg("THROTTLED: daily cap reached", today, ">=", dailyCap)
      return false
    }
  }

  // Per-location cap (A14): a busy project must not consume the global
  // budget. Counted from the local ledger because review files are shared by
  // every location. 0 (local default) disables the extra cap entirely.
  const project = meta.project || "unknown"
  const locationHash = meta.location ? locationDigest(meta.location) : null
  const perProjectCap = Number(config.max_reviews_per_day_per_project) || 0
  if (perProjectCap > 0) {
    const effectiveCap = dailyCap > 0 ? Math.min(perProjectCap, dailyCap) : perProjectCap
    const used = reviewLedgerCount({
      day: reviewLedgerDay(now),
      ...(locationHash ? { locationHash } : { project }),
    })
    if (used >= effectiveCap) {
      dbg("THROTTLED: per-location daily cap reached", used, ">=", effectiveCap)
      return false
    }
  }

  // Committing calls record the lock; peeking calls (commit: false) leave
  // throttle state untouched so the authoritative gate in
  // runReviewSubprocess can still admit this spawn (issue #14).
  if (commit) {
    const digest = contentHash(dedupeKey)
    try { writeFileSync(THROTTLE_FILE, `${now}:${digest}`) } catch {}
    const bytes = Buffer.byteLength(reviewMd, "utf8")
    appendReviewLedger({
      ts: now,
      day: reviewLedgerDay(now),
      project,
      location: locationHash,
      messages: typeof meta.messageCount === "number" ? meta.messageCount : null,
      bytes,
      tokens: Math.ceil(bytes / 4),
      session: meta.session ? contentHash(String(meta.session)) : null,
      trigger: meta.trigger || null,
      digest,
    })
  }
  return true
}

// --- Parallel review slots ----------------------------------------------
// A cross-process claim directory per allowed concurrent review. Setting
// max_concurrent_reviews to 0 (local default) keeps the old behaviour of no
// extra gate. A stale slot (crashed reviewer) is reclaimed after
// review_timeout_ms. The wrapper removes its slot via its EXIT trap.

export function acquireReviewSlot({ config = parseConfig(), now = Date.now(), slotDir = REVIEW_SLOT_DIR } = {}) {
  const max = Number(config.max_concurrent_reviews) || 0
  if (max <= 0) return { acquired: true, slot: null }
  try { mkdirSync(slotDir, { recursive: true }) } catch { return { acquired: false } }
  const timeout = Math.max(60000, Number(config.review_timeout_ms) || REVIEW_TIMEOUT_DEFAULT_MS)
  for (let attempt = 0; attempt < 2; attempt++) {
    for (let i = 0; i < max; i++) {
      const slot = join(slotDir, `slot-${i}`)
      try {
        mkdirSync(slot)
        return { acquired: true, slot }
      } catch (err) {
        if (err && err.code !== "EEXIST") continue
        let mtime = 0
        try { mtime = statSync(slot).mtimeMs } catch { continue }
        if (now - mtime > timeout) {
          const stale = `${slot}.stale-${process.pid}-${now}`
          try { renameSync(slot, stale) } catch {}
          try { rmSync(stale, { recursive: true, force: true }) } catch {}
        }
      }
    }
  }
  return { acquired: false }
}

export function releaseReviewSlot(slot) {
  if (!slot) return false
  try {
    rmSync(slot, { recursive: true, force: true })
    return true
  } catch {
    return false
  }
}

/**
 * Activity-coupled curator trigger (issue #23): decide whether the curator is
 * due. Replaces the never-shipped `opencode schedule` documented path.
 *
 * Due when `curator_interval_days` has elapsed since the curator's last run
 * (never-run counts as due) AND the spawn cooldown has expired. Set
 * `curator_interval_days: 0` to disable the automatic trigger entirely.
 * All inputs are injectable for testing.
 */
export function curatorDue({ config = parseConfig(), now = Date.now(), stateFile = CURATOR_STATE_FILE, cooldownFile = CURATOR_COOLDOWN_FILE } = {}) {
  const rawInterval = config.curator_interval_days
  if (rawInterval === 0 || rawInterval === "0") return { due: false, reason: "disabled" }
  const intervalDays = Number(rawInterval) > 0 ? Number(rawInterval) : 7
  let lastRunMs = 0
  try {
    const state = JSON.parse(readFileSync(stateFile, "utf-8"))
    // Python stores last_run as a date string ("YYYY-MM-DD"); Date.parse
    // gives UTC midnight — fine at day granularity.
    if (state.last_run) lastRunMs = Date.parse(state.last_run) || 0
  } catch {}
  if (now - lastRunMs < intervalDays * 86400000) {
    return { due: false, reason: "interval", intervalDays, lastRunMs }
  }
  try {
    const cd = parseInt(readFileSync(cooldownFile, "utf-8").trim(), 10) || 0
    if (now - cd < CURATOR_COOLDOWN_MS) return { due: false, reason: "cooldown" }
  } catch {}
  return { due: true, intervalDays, lastRunMs }
}

/**
 * Fire the curator via the wrapper's --curator mode when it is due.
 * Called from runReviewSubprocess after every successful review spawn, so
 * all three harness shells (v1, v2, pi) get identical behavior. The wrapper
 * enforces the real single-flight gate; this side adds the spawn cooldown
 * so a dead curator run is not re-attempted on every review.
 */
export function maybeSpawnCurator({ cwd, project, env, spawnFn, now = Date.now(), config, stateFile, cooldownFile } = {}) {
  try {
    const verdict = curatorDue({ ...(config ? { config } : {}), now, ...(stateFile ? { stateFile } : {}), ...(cooldownFile ? { cooldownFile } : {}) })
    if (!verdict.due) {
      dbg("CURATOR not due:", verdict.reason)
      return { ok: false, ...verdict }
    }
    // Record the cooldown BEFORE spawning (fail-safe: a killed run still
    // consumes it, mirroring the wrapper's record-start-before-run rule).
    try { writeFileSync(cooldownFile || CURATOR_COOLDOWN_FILE, String(now)) } catch {}
    const spawn = spawnFn || ((cmd, opts) => spawnDetached(cmd, opts))
    // Forward the caller's env UNCHANGED: the shells pin AUTOLEARN_HARNESS_BIN
    // per harness family, and dropping the pin would let the wrapper's PATH
    // fallback route a v1-pinned curator to opencode2 (or pi) — the binary-
    // shadowing failure mode. AUTOLEARN_CURATOR marks the run for debugging.
    spawn(wrapperCommand(["--curator"]), {
      cwd: cwd || process.cwd(),
      env: { ...process.env, AUTOLEARN_CURATOR: "1", ...(env || {}) },
    })
    const obs = { type: "curator_triggered", project: project || "unknown", interval_days: verdict.intervalDays }
    if (verdict.lastRunMs) obs.last_run = new Date(verdict.lastRunMs).toISOString().slice(0, 10)
    logObs(obs)
    dbg("CURATOR TRIGGERED (activity-coupled)", project || "unknown")
    return { ok: true }
  } catch (err) {
    dbg("maybeSpawnCurator failed:", err.message)
    return { ok: false, reason: "error", error: err.message }
  }
}

/**
 * Spawn a review subprocess via the wrapper script.
 * `messageCount`, `project`, and `trigger` are recorded in the observation
 * log (spec CM-RS-013); pass `log: false` to skip observation logging
 * (the v1 exit-review path stays silent, matching original behavior).
 * Returns { ok, reviewFile, reviewMd } — reviewMd is set even on failure so
 * callers can write the fallback file.
 */
// @spec CM-RS-007..CM-RS-013
export function runReviewSubprocess({ reviewMd, filePrefix = "review", title, cwd, env, messageCount, project, trigger, location, session, config, log = true }) {
  const budgets = config || parseConfig()
  // A14: bound the prompt before it reaches the wrapper. The retained head is
  // the durable header/instructions; the newest turns are kept. Local mode
  // keeps its previous unbounded review text.
  const limited = budgets.backend && budgets.backend !== "local"
  const maxBytes = limited ? (Number(budgets.max_review_tokens) || 6000) * 4 : 0
  const bounded = truncateReview(reviewMd, maxBytes)
  reviewMd = bounded.text
  if (bounded.truncated && log) {
    const bytes = Buffer.byteLength(reviewMd, "utf8")
    logObs({
      type: "review_slice",
      project: project || "unknown",
      trigger: trigger || "unknown",
      messages: typeof messageCount === "number" ? messageCount : null,
      bytes,
      tokens: Math.ceil(bytes / 4),
      limit_tokens: Number(budgets.max_review_tokens) || 6000,
    })
  }

  // Parallelism gate first: it must not consume the interval/ledger when the
  // machine is already at max_concurrent_reviews.
  const slotInfo = acquireReviewSlot({ config: budgets })
  if (!slotInfo.acquired) {
    dbg("REVIEW PAUSED: max_concurrent_reviews reached", { project, trigger })
    if (log) {
      logObs({ type: "review_paused", reason: "parallelism", project: project || "unknown", trigger: trigger || "unknown" })
    }
    return { ok: false, reviewFile: null, reviewMd, throttled: true, paused: true }
  }

  // Cross-process throttle: identical content never reviews twice, any
  // two reviews are separated by min_interval_ms (default 3 min), and the
  // daily/global and per-location caps bound total provider spend.
  // @spec CM-RS-020
  if (!throttleCheck(reviewMd, true, { config: budgets, project, location, messageCount, session, trigger })) {
    releaseReviewSlot(slotInfo.slot)
    dbg("REVIEW SUPPRESSED by throttle", { project, trigger })
    if (log) {
      logObs({ type: "review_throttled", project: project || "unknown", trigger: trigger || "unknown" })
    }
    return { ok: false, reviewFile: null, reviewMd, throttled: true }
  }

  // @spec CM-RS-007
  const reviewFile = join(REVIEWS_DIR, `${filePrefix}-${Date.now()}.md`)
  try {
    writeFileSync(reviewFile, reviewMd, { mode: 0o600 })
    try { chmodSync(reviewFile, 0o600) } catch {}
  } catch (err) {
    releaseReviewSlot(slotInfo.slot)
    throw err
  }
  dbg("REVIEW FILE WRITTEN", reviewFile)

  // @spec CM-RS-008, CM-RS-009, CM-RS-010
  // Pass the review FILE PATH, not the content: the wrapper streams the file
  // to the harness on stdin. Content-as-argv exceeds the Windows command-line
  // limit (32,767 chars) once the review passes ~32 KB and the spawn dies
  // with ENAMETOOLONG (issue #21).
  const args = [reviewFile, "--agent", "autolearn-reviewer", "--title", title]
  try {
    spawnDetached(wrapperCommand(args), {
      cwd: cwd || process.cwd(),
      env: {
        ...process.env,
        AUTOLEARN_REVIEWER: "1",
        ...(slotInfo.slot ? { AUTOLEARN_REVIEW_SLOT: slotInfo.slot } : {}),
        ...(env || {}),
      },
    })
  } catch (err) {
    releaseReviewSlot(slotInfo.slot)
    throw err
  }

  // @spec CM-RS-013
  if (log) {
    const obs = { type: "review_spawned", review_file: reviewFile }
    if (typeof messageCount === "number") obs.message_count = messageCount
    obs.project = project || "unknown"
    if (trigger) obs.trigger = trigger
    logObs(obs)
  }
  dbg("REVIEW SPAWNED OK via wrapper", reviewFile)

  // Activity-coupled curator trigger (issue #23): after every successful
  // review spawn, fire the curator if curator_interval_days has elapsed.
  // `env` is forwarded so the harness-binary pin reaches the curator too.
  maybeSpawnCurator({ cwd, project, env })

  // Note: sync push happens in the wrapper script AFTER the review
  // completes, not here — otherwise we'd push pre-review state.
  return { ok: true, reviewFile, reviewMd }
}
