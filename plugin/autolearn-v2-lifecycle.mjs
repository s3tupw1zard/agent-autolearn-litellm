/**
 * Autolearn Plugin — OpenCode V2 lifecycle state (A13).
 *
 * Pure, side-effect-free state machine behind plugin/autolearn-v2.js. It
 * turns the OpenCode 2.4.2 event stream into at most one review per
 * conversation slice, resolves real parent/child relations, bundles child
 * (subagent) turns into their root session, and keeps reviewer/curator
 * sessions out of the learning loop.
 *
 * Verified against the installed binary `opencode v2.4.2`
 * (~/.opencode/bin/opencode, ELF, not stripped) with string inspection. The
 * facts this module relies on are quoted in docs/designs/litellm-integration/
 * v2-lifecycle.md; the important ones:
 *
 *   Session.Info = { id, parentID?, fork?, projectID, agent?, model?, cost,
 *     tokens, outcome?, time{...}, title?, location, subpath?, metadata?,
 *     permissions?, revert? }
 *   session.created (bus) = { sessionID, projectID, location, subpath?,
 *     parentID?, slug, title?, agent?, model?, metadata?, permissions?, version }
 *   session.created (V1 compat) = { sessionID, info: SessionV1.Info } where
 *     info.parentID carries the same relation.
 *   session.forked = { sessionID, parentID, boundary, instructions? }
 *   session.compaction.ended = { sessionID, reason, model, native, text,
 *     cost, tokens } and is a durable event, so it carries
 *     durable.{aggregateID, seq, version}.
 *   session.execution.interrupted = { sessionID, reason } with reason in
 *     user | shutdown | superseded | inactivity.
 *
 * No imports outside Node builtins. The shell (autolearn-v2.js) owns all
 * I/O, spawning and redaction; this module only decides.
 */

import { readFileSync, renameSync, writeFileSync } from "fs"

export const REVIEWER_AGENTS = new Set(["autolearn-reviewer"])
// Exact titles the wrapper passes to `run --title` (a loose prefix would
// misclassify ordinary sessions in this repository).
export const REVIEWER_TITLES = new Set(["autolearn review", "autolearn exit review"])
export const THRESHOLD_DEFAULT = 5 // USER messages, like core.THRESHOLD_DEFAULT
export const IDLE_COOLDOWN_MS = 300000
export const MAX_TRACKED_SESSIONS = 50
export const MAX_TRACKED_DIGESTS = 8
export const MAX_CHECKPOINT_SESSIONS = 1024
export const CHECKPOINT_VERSION = 1

// FNV-1a: fast, dependency-free, stable across runtimes. It identifies a
// review slice, not a security boundary.
export function sliceHash(str) {
  let h = 0x811c9dc5
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i)
    h = Math.imul(h, 0x01000193)
  }
  return (h >>> 0).toString(16)
}

/**
 * Normalise both `session.created` shapes the binary ships: the native bus
 * event (flat fields) and the V1 compatibility event ({sessionID, info}).
 * Reading only one shape would silently lose parentID on the other.
 */
export function createdInfo(data = {}) {
  const info = data && typeof data.info === "object" && data.info ? data.info : {}
  const pick = (key) => data[key] !== undefined ? data[key] : info[key]
  return {
    sessionID: pick("sessionID") || info.id,
    parentID: pick("parentID") ?? null,
    title: pick("title"),
    agent: pick("agent"),
    location: pick("location"),
    subpath: pick("subpath"),
    projectID: pick("projectID"),
    fork: pick("fork"),
  }
}

function emptyState(id) {
  return {
    id,
    buffer: [],
    userMsgCount: 0,
    lastReviewUserMsg: 0,
    lastIdleReview: 0,
    isReviewer: false,
    isFork: false,
    parentID: null,
    section: 0,
    parentKnown: false,
    running: false,
    interrupted: null,
    lastInboxID: null,
    // section number → Set of reviewed slice digests (bounded)
    reviewed: new Map(),
    // digest reserved by the caller between candidate() and commit()
    pending: null,
  }
}

/**
 * Create the lifecycle.
 *
 * @param {object} opts
 * @param {() => object} [opts.getConfig]     read config at trigger time
 * @param {() => number} [opts.now]           injectable clock (tests)
 * @param {object} [opts.checkpoint]          { load(): {sessions}, save(sessions) }
 * @param {(sid: string) => string} [opts.project] unchanged project label helper
 * @param {number} [opts.maxSessions]         LRU bound
 * @param {(msg: string, ...rest: any[]) => void} [opts.log]
 */
export function createLifecycle(opts = {}) {
  const getConfig = opts.getConfig || (() => ({}))
  const now = opts.now || Date.now
  const checkpoint = opts.checkpoint || null
  const log = opts.log || (() => {})
  const maxSessions = opts.maxSessions || MAX_TRACKED_SESSIONS
  // A14: optional UTF-8 byte ceiling for the buffered conversation. 0 keeps
  // the message-count-only behaviour used by local mode.
  const maxConversationBytes = Number(opts.maxConversationBytes) || 0

  function capBuffer(unit, maxBuf) {
    if (unit.buffer.length > maxBuf) unit.buffer = unit.buffer.slice(-maxBuf)
    if (maxConversationBytes <= 0) return
    let total = unit.buffer.reduce((n, m) => n + Buffer.byteLength(m.content || "", "utf8"), 0)
    while (unit.buffer.length > 1 && total > maxConversationBytes) {
      const dropped = unit.buffer.shift()
      total -= Buffer.byteLength(dropped.content || "", "utf8")
    }
    if (unit.buffer.length === 1 && total > maxConversationBytes) {
      const only = unit.buffer[0]
      const raw = Buffer.from(only.content || "", "utf8")
      const tail = raw.subarray(Math.max(0, raw.length - maxConversationBytes))
        .toString("utf8").replace(/^\uFFFD+/, "")
      unit.buffer[0] = { ...only, content: tail }
    }
  }

  const sessions = new Map() // insertion order = recency (LRU)

  // Restore section/digest state so a restarted service does not review the
  // same slice again. Buffers are intentionally not persisted: the transcript
  // belongs to OpenCode, not to us.
  try {
    const saved = checkpoint?.load?.()
    if (saved && typeof saved === "object" && saved.sessions && typeof saved.sessions === "object") {
      for (const [sid, entry] of Object.entries(saved.sessions).slice(-MAX_CHECKPOINT_SESSIONS)) {
        if (!sid || typeof entry !== "object" || !entry) continue
        const st = emptyState(sid)
        st.section = Number.isFinite(entry.section) ? entry.section : 0
        if (Array.isArray(entry.digests)) {
          const set = new Set(entry.digests.filter((d) => typeof d === "string").slice(-MAX_TRACKED_DIGESTS))
          if (set.size) st.reviewed.set(st.section, set)
        }
        sessions.set(sid, st)
      }
    }
  } catch (err) {
    log("v2 lifecycle checkpoint load failed", err?.message)
  }

  function persist() {
    if (!checkpoint?.save) return
    try {
      const out = { version: CHECKPOINT_VERSION, sessions: {} }
      for (const st of sessions.values()) {
        const digests = [...(st.reviewed.get(st.section) || [])].slice(-MAX_TRACKED_DIGESTS)
        out.sessions[st.id] = { section: st.section, digests }
      }
      checkpoint.save(out)
    } catch (err) {
      // Losing the checkpoint only costs a duplicate review at worst; it must
      // never break event handling.
      log("v2 lifecycle checkpoint save failed", err?.message)
    }
  }

  function state(sid) {
    if (!sid) return null
    let st = sessions.get(sid)
    if (st) {
      // refresh recency so eviction is LRU and a long-lived lead is not
      // dropped in favor of its children
      sessions.delete(sid)
      sessions.set(sid, st)
      return st
    }
    st = emptyState(sid)
    sessions.set(sid, st)
    evict()
    return st
  }

  function hasChildren(sid) {
    for (const st of sessions.values()) if (st.parentID === sid) return true
    return false
  }

  function evict() {
    if (sessions.size <= maxSessions) return
    // Prefer a leaf with nothing buffered, then any leaf; never evict a
    // parent whose child is still tracked (that would silently re-root a
    // live child review).
    let victim = null
    for (const [sid, st] of sessions) {
      if (!hasChildren(sid) && st.buffer.length === 0) { victim = sid; break }
    }
    if (!victim) {
      // No empty leaf: drop the leaf holding the least buffered content.
      let smallest = null
      for (const [sid, st] of sessions) {
        if (hasChildren(sid)) continue
        if (!smallest || st.buffer.length < smallest.size) smallest = { id: sid, size: st.buffer.length }
      }
      victim = smallest?.id
    }
    if (!victim) victim = sessions.keys().next().value
    sessions.delete(victim)
  }

  // A reviewer/curator session is excluded for itself and everything below
  // it. The wrapper runs both with `--agent autolearn-reviewer`, so the agent
  // is the primary marker; the title is a second, exact marker. The parent
  // walk covers subagents the reviewer itself spawns.
  function isReviewer(sid) {
    let st = sessions.get(sid)
    const seen = new Set()
    while (st && !seen.has(st.id)) {
      if (st.isReviewer) return true
      seen.add(st.id)
      st = st.parentID ? sessions.get(st.parentID) : null
    }
    return false
  }

  // Root of the review unit. A known parentID chain is real; a dangling
  // parentID is NOT invented into a hierarchy — the session is reviewed as
  // its own unit (conservative fallback, documented).
  function rootOf(sid) {
    let st = sessions.get(sid)
    if (!st) return sid
    if (st.isFork) return sid // fork lineage is history, not live delegation
    const seen = new Set([sid])
    while (st.parentID && sessions.has(st.parentID) && !seen.has(st.parentID)) {
      const parent = sessions.get(st.parentID)
      if (parent.isFork) break
      seen.add(parent.id)
      st = parent
    }
    return st.id
  }

  function markReviewer(st) {
    if (!st || st.isReviewer) return
    st.isReviewer = true
    // Drop already buffered material: reviewer text must never reach a review.
    st.buffer = []
    log("v2 lifecycle: reviewer session excluded", st.id)
  }

  function sectionSet(st) {
    let set = st.reviewed.get(st.section)
    if (!set) {
      set = new Set()
      st.reviewed.set(st.section, set)
      // keep only the current section, older digests are unreachable
      for (const key of st.reviewed.keys()) if (key !== st.section) st.reviewed.delete(key)
    }
    return set
  }

  /**
   * Append one turn. Child turns land in the root buffer (lead bundling)
   * but do not advance the root's user-message threshold: the subagent's
   * task prompt was not typed by the human.
   */
  function append(sid, role, content, timestamp) {
    const st = state(sid)
    if (!st || isReviewer(sid)) return
    if (st.isFork && st.section === 0) {
      // A fork copies the origin transcript; reviewing it before compaction
      // would evaluate the same history twice under a new session ID.
      return
    }
    const unit = sessions.get(rootOf(sid)) || st
    if (unit.isReviewer) return
    unit.interrupted = null
    unit.buffer.push({ role, content, timestamp, sessionID: sid })
    capBuffer(unit, getConfig().max_conversation_buffer || 50)
  }

  function childRunning(rootID) {
    for (const st of sessions.values()) {
      if (st.id === rootID) continue
      if (st.running && rootOf(st.id) === rootID) return true
    }
    return false
  }

  function makeCandidate(rootID, trigger) {
    const st = sessions.get(rootID)
    if (!st || st.buffer.length === 0 || isReviewer(rootID)) return null
    // A non-inactivity abort (user, shutdown, superseded) leaves partial work:
    // never review it until new content arrives.
    if (st.interrupted && st.interrupted !== "inactivity") return null
    if (trigger === "idle" && st.running) return null
    if (childRunning(rootID)) return null
    const key = `${st.section}\n${st.buffer.map((m) => `${m.role}:${m.content}`).join("\n")}`
    const digest = sliceHash(key)
    if (st.pending === digest) return null
    if (sectionSet(st).has(digest)) return null
    st.pending = digest
    return {
      type: "review",
      sessionID: rootID,
      section: st.section,
      trigger,
      digest,
      messages: st.buffer.slice(),
    }
  }

  /**
   * Ask for a review candidate. Two triggers exist:
   *  - "threshold": the root crossed review_threshold user messages
   *  - "idle": the root settled, cooldown elapsed, buffer has > 2 turns
   * Returns null when the trigger is not due or this exact slice was already
   * reviewed. The caller decides admission (core throttle) and then calls
   * commit(); on refusal it calls release() so the slice can be retried.
   */
  function candidate(sid, trigger) {
    const rootID = rootOf(sid)
    if (rootID !== sid) return null // children never trigger their own review
    const st = sessions.get(rootID)
    if (!st) return null
    const config = getConfig()

    if (trigger === "threshold") {
      const threshold = config.review_threshold || THRESHOLD_DEFAULT
      if (st.userMsgCount - st.lastReviewUserMsg < threshold) return null
      const unit = makeCandidate(rootID, trigger)
      if (unit) st.lastReviewUserMsg = st.userMsgCount
      return unit
    }

    if (trigger === "idle") {
      if (config.session_review_on_idle === false) return null
      if (st.buffer.length <= 2) return null
      const cooldown = config.idle_cooldown_ms || IDLE_COOLDOWN_MS
      if (now() - st.lastIdleReview < cooldown) return null
      const unit = makeCandidate(rootID, trigger)
      if (unit) st.lastIdleReview = now()
      return unit
    }
    return null
  }

  /** Reserve the slice: clear the consumed buffer and remember the digest. */
  function commit(unit) {
    if (!unit) return false
    const st = sessions.get(unit.sessionID)
    if (!st || st.pending !== unit.digest) return false
    const set = sectionSet(st)
    if (set.has(unit.digest)) {
      st.pending = null
      return false
    }
    set.add(unit.digest)
    while (set.size > MAX_TRACKED_DIGESTS) set.delete(set.values().next().value)
    st.buffer = []
    st.pending = null
    persist()
    return true
  }

  /** The caller refused the spawn (throttle/reload): keep the content. */
  function release(unit) {
    if (!unit) return
    const st = sessions.get(unit.sessionID)
    if (st && st.pending === unit.digest) st.pending = null
  }

  function endSection(sid, sequence) {
    const st = sessions.get(sid)
    if (!st) return false
    const next = Number.isFinite(sequence) ? sequence : st.section + 1
    if (next <= st.section) return false // replayed/older compaction: idempotent
    st.section = next
    st.reviewed.delete(next)
    st.pending = null
    persist()
    return true
  }

  /**
   * Handle one event. Returns actions the shell must perform; it never
   * throws, never awaits and never blocks a session. Action shapes:
   *   {type:"review", ...unit}
   *   {type:"section", sessionID, sequence}   → recall.endSection
   *   {type:"forget", sessionID}              → recall.forgetSession
   */
  function handle(event) {
    const actions = []
    try {
      const type = event?.type
      const data = event?.data ?? event?.properties ?? {}
      const sid = data?.sessionID ?? data?.info?.id
      if (!sid) return actions

      switch (type) {
        case "session.created": {
          const info = createdInfo(data)
          const st = state(info.sessionID || sid)
          if (info.title) st.title = info.title
          if (info.location) st.location = info.location
          if (info.subpath) st.subpath = info.subpath
          // Classify BEFORE folding early content: reviewer output must never
          // enter a parent's buffer.
          if (typeof info.agent === "string" && REVIEWER_AGENTS.has(info.agent)) markReviewer(st)
          if (typeof info.title === "string" && REVIEWER_TITLES.has(info.title)) markReviewer(st)
          if (info.fork) st.isFork = true
          if (info.parentID) {
            st.parentID = info.parentID
            st.parentKnown = sessions.has(info.parentID)
            // A turn can arrive before its session.created event. Once the
            // relation is known, fold that early content into the root so it
            // is not stranded on a child that can never trigger a review.
            const parent = sessions.get(info.parentID)
            if (parent && !parent.isReviewer && !st.isReviewer && st.buffer.length) {
              parent.buffer.push(...st.buffer)
              st.buffer = []
              capBuffer(parent, getConfig().max_conversation_buffer || 50)
            }
          }
          break
        }

        case "session.forked": {
          const st = state(sid)
          st.isFork = true
          if (typeof data.parentID === "string") {
            st.parentID = data.parentID
            st.parentKnown = sessions.has(data.parentID)
          }
          st.buffer = []
          break
        }

        case "session.step.started": {
          const st = state(sid)
          st.running = true
          st.interrupted = null
          if (typeof data.agent === "string" && REVIEWER_AGENTS.has(data.agent)) markReviewer(st)
          break
        }

        case "session.compaction.ended": {
          if (isReviewer(sid)) break
          // Ensure a state even when the created event was missed (plugin
          // loaded mid-session): compaction must always open a recall section.
          state(sid)
          if (endSection(sid, data?.durable?.seq ?? event?.durable?.seq)) {
            actions.push({ type: "section", sessionID: sid, sequence: sessions.get(sid).section })
          }
          break
        }

        case "session.deleted": {
          sessions.delete(sid)
          persist()
          actions.push({ type: "forget", sessionID: sid })
          break
        }

        case "session.inbox.enqueued": {
          if (isReviewer(sid)) break
          const st = state(sid)
          if (data.inboxID && st.lastInboxID === data.inboxID) break
          if (data.inboxID) st.lastInboxID = data.inboxID
          const item = data.item
          // 2.4.2 inbox items are user | synthetic | compaction | move;
          // only a human turn may advance the threshold.
          if (item?.type !== "user") break
          const text = item?.payload?.text
          if (typeof text !== "string" || !text) break
          append(sid, "user", text, new Date(now()).toISOString())
          const root = sessions.get(rootOf(sid))
          if (root && root.id === sid) root.userMsgCount++
          break
        }

        case "session.step.ended": {
          // A step ending does not end the execution; running state comes
          // from session.execution.* so a lead with a live child is not
          // reviewed mid-flight.
          state(sid)
          break
        }

        case "session.execution.started": {
          const st = state(sid)
          st.running = true
          st.interrupted = null
          break
        }

        case "session.execution.succeeded": {
          const st = state(sid)
          st.running = false
          const unit = candidate(rootOf(sid), "idle")
          if (unit) actions.push(unit)
          break
        }

        case "session.execution.failed": {
          const st = state(sid)
          st.running = false
          st.interrupted = null
          const unit = candidate(rootOf(sid), "idle")
          if (unit) actions.push(unit)
          break
        }

        case "session.execution.interrupted": {
          const st = state(sid)
          st.running = false
          st.interrupted = data?.reason || "unknown"
          // A user/system abort is not a quiet moment: partial work must not
          // be reviewed, and a shutdown must not spawn a subprocess.
          if (st.interrupted === "inactivity") {
            const unit = candidate(rootOf(sid), "idle")
            if (unit) actions.push(unit)
          }
          break
        }

        case "session.idle": {
          const st = state(sid)
          st.running = false
          const unit = candidate(rootOf(sid), "idle")
          if (unit) actions.push(unit)
          break
        }
      }
    } catch (err) {
      log("v2 lifecycle event error", err?.message)
    }
    return actions
  }

  return {
    handle,
    candidate,
    commit,
    release,
    endSection,
    rootOf,
    isReviewer,
    append: (sid, role, content) => append(sid, role, content, new Date(now()).toISOString()),
    state,
    size: () => sessions.size,
    snapshot: () => {
      const out = { version: CHECKPOINT_VERSION, sessions: {} }
      for (const st of sessions.values()) {
        out.sessions[st.id] = { section: st.section, digests: [...(st.reviewed.get(st.section) || [])] }
      }
      return out
    },
  }
}

/**
 * File-backed checkpoint for the lifecycle. Writes are atomic (temp + rename)
 * and never throw into the event handler. A missing or corrupt file means
 * "fresh process", which is safe: at worst one slice is reviewed twice.
 */
export function createFileCheckpoint(file) {
  return {
    load() {
      try {
        return JSON.parse(readFileSync(file, "utf-8"))
      } catch {
        return null
      }
    },
    save(state) {
      try {
        const tmp = `${file}.${process.pid}.tmp`
        writeFileSync(tmp, JSON.stringify(state))
        renameSync(tmp, file)
      } catch {}
    },
  }
}
