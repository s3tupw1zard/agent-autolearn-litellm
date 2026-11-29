/**
 * Autolearn Plugin — OpenCode v2 shell.
 *
 * Same self-improvement loop as the v1 plugin (plugin/autolearn.js), adapted
 * to the v2 plugin API: a plain-object plugin whose setup() subscribes to the
 * server's event stream. All shared learning logic lives in
 * ./autolearn-core.mjs; the v2 lifecycle state (parents, sections, dedupe,
 * reviewer exclusion, lead bundling) lives in ./autolearn-v2-lifecycle.mjs.
 *
 * Deliberately imports NOTHING beyond Node/Bun builtins and the local core —
 * the v2 plugin package (@opencode-ai/plugin) is not required at runtime, so
 * this file resolves in any project without node_modules.
 *
 * Verified against the installed `opencode v2.4.2` binary (A13):
 *   session.created            { sessionID, projectID, location, subpath?,
 *                                parentID?, slug, title?, agent?, ... }
 *                                (the V1 compat shape nests these in `info`)
 *   session.forked             { sessionID, parentID, boundary, ... }
 *   session.compaction.ended   { sessionID, reason, model, text, ... } (durable)
 *   session.inbox.enqueued     { sessionID, inboxID, item: { type, payload } }
 *   session.step.started       { sessionID, assistantMessageID, agent, model }
 *   session.text.ended         { sessionID, assistantMessageID, ordinal, text }
 *   session.step.ended         { sessionID, assistantMessageID, finish }
 *   session.execution.*        { sessionID } (started/succeeded/failed)
 *   session.execution.interrupted { sessionID, reason: user|shutdown|superseded|inactivity }
 *   session.idle               { sessionID }
 *
 * The v2 event stream is location-scoped: each plugin instance receives
 * events for sessions in its own location, so state is tracked per session
 * without a global primary-instance guard (unlike v1). Reviews are deduped
 * per session section (sessionID + compaction sequence + content slice) and
 * survive a service restart through a small checkpoint.
 *
 * Environment variables: same as v1 (AUTOLEARN_HOME, AUTOLEARN_DISABLED,
 * AUTOLEARN_DEBUG).
 */

import { writeFileSync } from "fs"
import { join } from "path"
import * as core from "./autolearn-core.mjs"
import { createFileCheckpoint, createLifecycle } from "./autolearn-v2-lifecycle.mjs"

const MAX_PENDING_TEXTS = 200

// Explicit subscription list (A14): an empty/unknown type list is dropped by
// OpenCode 2.4.2, and subscribing to everything makes the plugin parse events
// it can never use. Keep this list in sync with lifecycle.handle().
export const SUBSCRIBED_EVENT_TYPES = Object.freeze([
  "session.created",
  "session.forked",
  "session.step.started",
  "session.step.ended",
  "session.text.ended",
  "session.compaction.ended",
  "session.deleted",
  "session.inbox.enqueued",
  "session.idle",
  "execution.started",
  "execution.succeeded",
  "execution.failed",
  "execution.interrupted",
])

export default {
  id: "autolearn",
  async setup(ctx) {
    if (process.env.AUTOLEARN_DISABLED === "1") return
    if (process.env.AUTOLEARN_REVIEWER === "1") {
      core.dbg("SKIPPING (v2): reviewer session, not counting turns")
      return
    }

    const backend = await core.memoryBackend()
    const localMemory = backend === "local"
    core.ensureStore({ localMemory })
    // Local mode keeps the flat persona config. LiteLLM mode reads the typed
    // budgets (defaults, YAML, env) through the CLI so the plugin never
    // duplicates config precedence; the conservative fallback lives in core.
    let config = localMemory ? core.parseConfig() : await core.loadBudgets()
    const refreshBudgets = async () => {
      if (localMemory) return
      try {
        config = await core.loadBudgets()
      } catch (err) {
        core.dbg("BUDGET REFRESH FAILED (v2)", err?.message)
      }
    }
    const getConfig = () => {
      // OpenCode runs for weeks; a startup-cached config makes live triage
      // edits invisible. Local mode re-reads on every trigger. LiteLLM mode
      // refreshes asynchronously (see refreshBudgets call sites) because the
      // typed loader is a subprocess.
      if (localMemory) config = core.parseConfig()
      return config
    }
    const directory = ctx?.location?.directory || ctx?.directory || process.cwd()
    const projectName = () => String(directory).split("/").pop() || "unknown"

    core.dbg("PLUGIN LOADED (v2)", { directory, version: ctx?.app?.version })

    core.injectInstructions({ localMemory })
    let recall
    if (localMemory) {
      core.composeContext()
    } else if (typeof ctx.session?.hook === "function") {
      // The service can host multiple locations; never use a process-wide
      // AGENT_PROJECT_NAME or a directory basename to select their records.
      const project = core.recallProject(ctx.location?.directory, ctx.options?.project)
      // Persist only the last compaction sequence per session: recall itself
      // is transient per section, but after a restart a replayed compaction
      // event must not reset an already-injected section into a second copy.
      const recallStore = createFileCheckpoint(join(core.AL_HOME, ".v2-recall.json"))
      const saved = recallStore.load()
      const sections = new Map()
      if (saved && typeof saved.sessions === "object" && saved.sessions) {
        for (const [sid, sequence] of Object.entries(saved.sessions)) {
          sections.set(sid, { sequence: Number.isFinite(sequence) ? sequence : 0, started: false })
        }
      }
      recall = core.createRecallHook({
        backend, project, sections,
        persist: (sequences) => recallStore.save({ version: 1, sessions: sequences }),
      })
      await ctx.session.hook("context", recall.context)
    } else {
      console.warn("[autolearn] This OpenCode version does not support the LiteLLM recall hook.")
    }
    core.syncBackground("pull")

    const lifecycle = createLifecycle({
      getConfig,
      checkpoint: createFileCheckpoint(join(core.AL_HOME, ".v2-lifecycle.json")),
      log: core.dbg,
      // A14: cap the buffered conversation (bytes) before a central review
      // payload is built. Local mode keeps the message-count-only behaviour.
      maxConversationBytes: localMemory ? 0 : (Number(config.max_review_tokens) || 6000) * 4,
    })
    // assistantMessageID → accumulated text, captured on session.text.ended
    const assistantTexts = new Map()
    let reviewInProgress = false

    // @spec CM-RS-003, CM-RS-004, CM-RS-005 (v2: turn boundary instead of idle-only)
    function runReview(unit) {
      if (reviewInProgress) {
        // Keep the content for the next trigger; the throttle would also
        // serialize this, but this avoids a pointless review file.
        lifecycle.release(unit)
        return
      }
      const reviewText = unit.messages.map((m) => m.content).join(" ")
      if (reviewText.includes(core.REVIEW_HEADING)) {
        // Depth guard: never review review output. Marking the slice as
        // reviewed also clears the buffer.
        core.dbg("SKIPPING: buffer contains review content (depth guard)")
        lifecycle.commit(unit)
        return
      }
      // Speculate on the review content BEFORE clearing the buffer: if the
      // throttle denies the spawn (busy window / duplicate), the buffer stays
      // intact and this content rides the NEXT trigger instead of being lost.
      // PEEK ONLY (commit: false): committing here would write the lock that
      // the authoritative gate in runReviewSubprocess then matches against,
      // suppressing every review (issue #14).
      const reviewMd = core.formatReview(unit.messages, {
        project: projectName(), trigger: unit.trigger,
      })
      const budgets = getConfig()
      // Bound the prompt before the speculative peek so the peek and the
      // authoritative gate hash identical content. Local mode keeps the
      // previous unbounded review text.
      const maxBytes = budgets.backend && budgets.backend !== "local"
        ? (Number(budgets.max_review_tokens) || 6000) * 4
        : 0
      const bounded = core.truncateReview(reviewMd, maxBytes)
      const reviewBody = bounded.text
      const throttleMeta = {
        config: budgets,
        project: projectName(),
        location: directory,
        messageCount: unit.messages.length,
        session: unit.sessionID,
        trigger: unit.trigger,
      }
      if (!core.throttleCheck(reviewBody, false, throttleMeta)) {
        core.dbg("REVIEW QUEUED by throttle (v2)", unit.messages.length, "messages, trigger", unit.trigger)
        lifecycle.release(unit)
        return
      }

      reviewInProgress = true
      core.dbg("SPAWN REVIEW (v2)", unit.messages.length, "messages, trigger", unit.trigger)

      try {
        const result = core.runReviewSubprocess({
          reviewMd: reviewBody,
          title: "autolearn review",
          cwd: directory,
          // Pin the wrapper to the v2 binary so reviews run on the same
          // OpenCode version that spawned them (v2 has no `session delete`
          // CLI; the wrapper uses the HTTP API for opencode2).
          env: { AUTOLEARN_OPENCODE_BIN: "opencode2" },
          messageCount: unit.messages.length,
          project: projectName(),
          trigger: unit.trigger,
          location: directory,
          session: unit.sessionID,
          config: budgets,
        })
        if (!result.ok) {
          // Paused by the parallelism slot or refused by the throttle: keep
          // the slice pending so it rides the next trigger instead of losing
          // the turns that lifecycle.commit() would clear.
          lifecycle.release(unit)
          core.dbg("REVIEW NOT SPAWNED (v2)", { throttled: result.throttled, paused: result.paused })
          return
        }
        // Reserve the slice (sessionID + section + content digest) only after
        // the spawn was admitted, so a refusal never discards the buffer.
        lifecycle.commit(unit)
        core.cleanStaleReviews(budgets)
        void refreshBudgets()
      } catch (err) {
        // @spec CM-RS-011, CM-RS-012
        lifecycle.release(unit)
        core.dbg("REVIEW SPAWN FAILED (v2)", err.message)
        console.error("[autolearn] Review spawn failed:", err.message)
        try {
          writeFileSync(join(core.AL_HOME, `review-failed-${Date.now()}.md`), reviewBody, { mode: 0o600 })
        } catch {}
      } finally {
        // @spec CM-RS-005
        reviewInProgress = false
      }
    }

    function dispatch(actions) {
      for (const action of actions) {
        if (action.type === "review") runReview(action)
        else if (action.type === "section") recall?.endSection(action.sessionID, action.sequence)
        else if (action.type === "forget") recall?.forgetSession(action.sessionID)
      }
    }

    function handleEvent(event) {
      const type = event?.type
      const data = event?.data ?? event?.properties ?? {}
      const sid = data.sessionID ?? data.info?.id

      const actions = lifecycle.handle(event)

      // @spec SYNC-PROTO-012 — pull once per root session, not for every
      // subagent or for the reviewer's own sessions.
      if (type === "session.created" && sid) {
        const st = lifecycle.state(sid)
        if (st && !st.parentID && !lifecycle.isReviewer(sid)) core.syncBackground("pull")
        if (!localMemory) void refreshBudgets()
      }

      // @spec CM-TC-002 (v2: full text delivered at part end; a message
      // with several text parts accumulates them all)
      if (type === "session.text.ended" && sid && data.assistantMessageID) {
        if (!lifecycle.isReviewer(sid) && typeof data.text === "string" && data.text) {
          if (assistantTexts.size > MAX_PENDING_TEXTS) {
            assistantTexts.delete(assistantTexts.keys().next().value)
          }
          const id = data.assistantMessageID
          const prev = assistantTexts.get(id)
          assistantTexts.set(id, prev ? `${prev}\n\n${data.text}` : data.text)
        }
      }

      // @spec CM-TC-005 (v2: assistant text buffered at step end; the
      // threshold counter is USER messages — see CM-TC-004/CM-RS-001).
      // Dedupe is the assistantTexts entry itself: a step that produced no
      // text (tool-only steps of the same message) finds nothing to count,
      // and consuming the entry prevents recounting on later steps.
      if (type === "session.step.ended" && sid && data.assistantMessageID) {
        const text = assistantTexts.get(data.assistantMessageID)
        if (text) {
          assistantTexts.delete(data.assistantMessageID)
          if (!lifecycle.isReviewer(sid)) {
            lifecycle.append(sid, "assistant", core.redact(core.truncate(text, 2000)))
            // @spec CM-RS-001, CM-RS-002 (the threshold counts USER messages;
            // the check runs here because assistant completion is the exchange
            // boundary — the review always covers complete exchanges.)
            const unit = lifecycle.candidate(sid, "threshold")
            if (unit) {
              core.dbg("TRIGGERING REVIEW (v2) after user msg", lifecycle.state(sid)?.userMsgCount)
              actions.push(unit)
            }
          }
        }
      }

      dispatch(actions)
    }

    const controller = new AbortController()
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({
          signal: controller.signal,
          types: SUBSCRIBED_EVENT_TYPES,
        })) {
          try {
            handleEvent(event)
          } catch (err) {
            core.dbg("EVENT ERROR (v2)", err.message)
            console.error("[autolearn] Event error:", err.message)
          }
        }
      } catch (err) {
        core.dbg("EVENT STREAM ENDED (v2)", err?.message)
      }
    })()

    return () => {
      controller.abort()
      core.dbg("PLUGIN UNLOADED (v2)")
    }
  },
}
