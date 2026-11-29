/**
 * A13 lifecycle tests — synthetic OpenCode 2.4.2 events, no real OpenCode.
 *
 * Run: node plugin/test_v2_lifecycle.mjs
 *
 * The lifecycle module is the pure decision layer behind
 * plugin/autolearn-v2.js, so these tests exercise exactly the logic the shell
 * wires to the event stream: parent/child resolution, lead bundling, section
 * dedupe, compaction, restart, aborts, reviewer exclusion and parallelism.
 */

import assert from "node:assert/strict"
import test from "node:test"
import {
  createLifecycle, createdInfo, sliceHash, THRESHOLD_DEFAULT,
} from "./autolearn-v2-lifecycle.mjs"

const BASE_CONFIG = {
  review_threshold: 2,
  session_review_on_idle: true,
  idle_cooldown_ms: 1000,
  max_conversation_buffer: 50,
}

function fixedClock(start = 1000) {
  let value = start
  return {
    now: () => value,
    advance: (ms) => { value += ms },
  }
}

function make(overrides = {}) {
  const clock = fixedClock()
  const lc = createLifecycle({
    getConfig: () => ({ ...BASE_CONFIG, ...(overrides.config || {}) }),
    now: clock.now,
    checkpoint: overrides.checkpoint,
    maxSessions: overrides.maxSessions,
    maxConversationBytes: overrides.maxConversationBytes,
    log: () => {},
  })
  return { lc, clock }
}

let inbox = 0
function created(sid, data = {}) {
  return { type: "session.created", data: { sessionID: sid, title: sid, ...data } }
}
function createdV1(sid, info = {}) {
  return { type: "session.created", data: { sessionID: sid, info: { id: sid, parentID: null, title: sid, ...info } } }
}
function user(sid, text, inboxID) {
  return {
    type: "session.inbox.enqueued",
    data: { sessionID: sid, inboxID: inboxID || `inbox-${++inbox}`, item: { type: "user", payload: { text } } },
  }
}
function synthetic(sid, text) {
  return {
    type: "session.inbox.enqueued",
    data: { sessionID: sid, inboxID: `inbox-${++inbox}`, item: { type: "synthetic", payload: { text } } },
  }
}
function compaction(sid, seq) {
  return {
    type: "session.compaction.ended",
    data: { sessionID: sid, reason: "auto", text: "summary" },
    durable: { aggregateID: sid, seq, version: 1 },
  }
}
function execution(sid, kind, reason) {
  return { type: `session.execution.${kind}`, data: reason ? { sessionID: sid, reason } : { sessionID: sid } }
}

test("createdInfo normalises the native and V1-compat session.created shapes", () => {
  assert.deepEqual(
    (({ sessionID, parentID, title }) => ({ sessionID, parentID, title }))(
      createdInfo({ sessionID: "a", parentID: "p", title: "t" })),
    { sessionID: "a", parentID: "p", title: "t" },
  )
  const v1 = createdInfo({ sessionID: "b", info: { id: "b", parentID: "p", title: "t" } })
  assert.equal(v1.parentID, "p")
  assert.equal(v1.title, "t")
  assert.equal(createdInfo({ sessionID: "c" }).parentID, null)
})

test("child turns are bundled into the root session and never trigger their own review", () => {
  const { lc } = make()
  lc.handle(created("root"))
  lc.handle(created("child", { parentID: "root" }))
  assert.equal(lc.rootOf("child"), "root")

  lc.handle(user("root", "hello"))
  lc.handle(user("child", "subagent task"))
  lc.append("child", "assistant", "subagent answer")
  lc.append("root", "assistant", "root answer")

  const unit = lc.candidate("root", "idle")
  assert.ok(unit, "root review is due")
  assert.deepEqual(unit.messages.map((m) => m.content),
    ["hello", "subagent task", "subagent answer", "root answer"])
  assert.equal(lc.candidate("child", "idle"), null, "child never triggers independently")
  assert.equal(lc.candidate("child", "threshold"), null)
  // The subagent task prompt is not a human turn and must not advance the
  // root's threshold counter.
  assert.equal(lc.state("root").userMsgCount, 1)
})

test("lead bundling covers nested subsessions", () => {
  const { lc } = make()
  lc.handle(created("lead"))
  lc.handle(created("child", { parentID: "lead" }))
  lc.handle(created("grandchild", { parentID: "child" }))
  assert.equal(lc.rootOf("grandchild"), "lead")
  lc.append("grandchild", "assistant", "deep")
  assert.equal(lc.state("lead").buffer.at(-1).content, "deep")
  assert.equal(lc.state("lead").buffer.at(-1).sessionID, "grandchild")
})

test("a dangling parentID is not invented into a hierarchy", () => {
  const { lc } = make()
  lc.handle(created("orphan", { parentID: "ghost" }))
  assert.equal(lc.rootOf("orphan"), "orphan")
  lc.handle(user("orphan", "standalone"))
  lc.append("orphan", "assistant", "answer")
  lc.append("orphan", "assistant", "more")
  assert.ok(lc.candidate("orphan", "idle"), "orphan reviews as its own unit")
})

test("worktree sessions stay separate review units", () => {
  const { lc } = make()
  lc.handle(created("main", { location: { directory: "/repo" } }))
  lc.handle(created("wt", { location: { directory: "/repo/.worktrees/x" }, subpath: ".worktrees/x" }))
  lc.append("main", "assistant", "main work")
  lc.append("wt", "assistant", "worktree work")
  lc.append("main", "assistant", "main more")
  lc.append("wt", "assistant", "worktree more")
  assert.equal(lc.state("main").buffer[0].content, "main work")
  assert.equal(lc.state("wt").buffer[0].content, "worktree work")
  assert.equal(lc.size(), 2)
})

test("duplicate delivery of the same inbox item and the same slice is reviewed once", () => {
  const { lc } = make()
  lc.handle(created("s"))
  lc.handle(user("s", "once", "same-inbox"))
  lc.handle(user("s", "once", "same-inbox"))
  assert.equal(lc.state("s").buffer.length, 1)
  lc.handle(synthetic("s", "not a turn"))
  assert.equal(lc.state("s").buffer.length, 1)

  lc.append("s", "assistant", "a1")
  lc.append("s", "assistant", "a2")
  const unit = lc.candidate("s", "idle")
  assert.ok(unit)
  assert.equal(lc.commit(unit), true)
  assert.equal(lc.candidate("s", "idle"), null, "identical slice is not repeatable")
})

test("compaction opens a new section; replayed sequences are ignored", () => {
  const { lc, clock } = make()
  lc.handle(created("s"))
  lc.handle(user("s", "u1"))
  lc.append("s", "assistant", "a1")
  lc.append("s", "assistant", "a2")
  const first = lc.candidate("s", "idle")
  assert.equal(lc.commit(first), true)
  assert.equal(lc.state("s").section, 0)

  clock.advance(2000)
  let actions = lc.handle(compaction("s", 5))
  assert.deepEqual(actions, [{ type: "section", sessionID: "s", sequence: 5 }])
  assert.equal(lc.state("s").section, 5)

  assert.deepEqual(lc.handle(compaction("s", 5)), [], "equal sequence is a replay")
  assert.deepEqual(lc.handle(compaction("s", 4)), [], "older sequence is a replay")

  clock.advance(2000)
  actions = lc.handle(compaction("s", 6))
  assert.deepEqual(actions, [{ type: "section", sessionID: "s", sequence: 6 }])
})

test("the same content may be reviewed again only in a new section", () => {
  const { lc, clock } = make()
  lc.handle(created("s"))
  lc.append("s", "assistant", "same")
  lc.append("s", "assistant", "slice")
  lc.append("s", "assistant", "text")
  const first = lc.candidate("s", "idle")
  assert.ok(first)
  assert.equal(lc.commit(first), true)

  clock.advance(2000)
  lc.handle(compaction("s", 1))
  lc.append("s", "assistant", "same")
  lc.append("s", "assistant", "slice")
  lc.append("s", "assistant", "text")
  const second = lc.candidate("s", "idle")
  assert.ok(second, "post-compaction slice is a new section")
  assert.equal(lc.commit(second), true)
})

test("a restarted service does not review the same slice again", () => {
  let stored = null
  const checkpoint = {
    load: () => stored,
    save: (state) => { stored = JSON.parse(JSON.stringify(state)) },
  }
  const { lc } = make({ checkpoint })
  lc.handle(created("s"))
  lc.append("s", "assistant", "one")
  lc.append("s", "assistant", "two")
  lc.append("s", "assistant", "three")
  const unit = lc.candidate("s", "idle")
  assert.equal(lc.commit(unit), true)
  assert.ok(stored.sessions.s, "checkpoint written")

  // New process: buffers are gone, section + digests are restored.
  const restarted = createLifecycle({
    getConfig: () => BASE_CONFIG, now: () => 5000, checkpoint, log: () => {},
  })
  restarted.handle(created("s"))
  restarted.append("s", "assistant", "one")
  restarted.append("s", "assistant", "two")
  restarted.append("s", "assistant", "three")
  assert.equal(restarted.candidate("s", "idle"), null, "same slice after restart is deduped")
})

test("session.deleted forgets buffered state and its checkpoint entry", () => {
  let stored = null
  const checkpoint = {
    load: () => stored,
    save: (state) => { stored = JSON.parse(JSON.stringify(state)) },
  }
  const { lc } = make({ checkpoint })
  lc.handle(created("s"))
  lc.append("s", "assistant", "one")
  lc.append("s", "assistant", "two")
  assert.equal(lc.state("s").buffer.length, 2)

  const actions = lc.handle({ type: "session.deleted", data: { sessionID: "s" } })
  assert.deepEqual(actions, [{ type: "forget", sessionID: "s" }])
  assert.equal(stored.sessions.s, undefined, "checkpoint no longer lists the deleted session")
  assert.equal(lc.size(), 0, "the session is dropped from memory")

  // A later session that reuses the id must not inherit the deleted buffer.
  lc.handle(created("s"))
  assert.equal(lc.state("s").buffer.length, 0)
  assert.deepEqual(lc.snapshot().sessions.s.digests, [])
})

test("user/system aborts do not review; inactivity does", () => {
  for (const reason of ["user", "shutdown", "superseded"]) {
    const { lc, clock } = make()
    lc.handle(created("s"))
    lc.append("s", "assistant", "a")
    lc.append("s", "assistant", "b")
    lc.append("s", "assistant", "c")
    assert.deepEqual(lc.handle(execution("s", "interrupted", reason)), [], reason)
    clock.advance(2000)
    assert.deepEqual(lc.handle({ type: "session.idle", data: { sessionID: "s" } }), [], `${reason}: idle after abort`)
  }

  const { lc } = make()
  lc.handle(created("s"))
  lc.append("s", "assistant", "a")
  lc.append("s", "assistant", "b")
  lc.append("s", "assistant", "c")
  const actions = lc.handle(execution("s", "interrupted", "inactivity"))
  assert.equal(actions.length, 1)
  assert.equal(actions[0].type, "review")
})

test("reviewer and curator sessions are excluded, including their children", () => {
  const { lc } = make()
  lc.handle(created("reviewer", { agent: "autolearn-reviewer" }))
  lc.handle(user("reviewer", "review this"))
  lc.append("reviewer", "assistant", "review output")
  assert.equal(lc.state("reviewer").buffer.length, 0)
  assert.equal(lc.candidate("reviewer", "idle"), null)

  lc.handle(created("reviewer-child", { parentID: "reviewer" }))
  assert.equal(lc.isReviewer("reviewer-child"), true)
  lc.handle(user("reviewer-child", "search"))
  assert.equal(lc.state("reviewer-child").buffer.length, 0)

  lc.handle(created("titled", { title: "autolearn review" }))
  lc.handle(user("titled", "x"))
  assert.equal(lc.state("titled").buffer.length, 0)
})

test("a session that becomes a reviewer later is cleared", () => {
  const { lc } = make()
  lc.handle(created("s"))
  lc.handle(user("s", "buffered"))
  lc.handle({ type: "session.step.started", data: { sessionID: "s", agent: "autolearn-reviewer" } })
  assert.equal(lc.state("s").buffer.length, 0)
  assert.equal(lc.candidate("s", "idle"), null)
})

test("parallel sessions keep independent buffers and one is never reviewed twice", () => {
  const { lc, clock } = make()
  lc.handle(created("a"))
  lc.handle(created("b"))
  lc.handle(user("a", "a-user"))
  lc.handle(user("b", "b-user"))
  lc.append("a", "assistant", "a-1")
  lc.append("b", "assistant", "b-1")
  lc.append("a", "assistant", "a-2")
  lc.append("b", "assistant", "b-2")

  const unitA = lc.candidate("a", "idle")
  const unitB = lc.candidate("b", "idle")
  assert.ok(unitA && unitB)
  assert.notEqual(unitA.digest, unitB.digest)
  assert.deepEqual(unitA.messages.map((m) => m.content), ["a-user", "a-1", "a-2"])
  assert.deepEqual(unitB.messages.map((m) => m.content), ["b-user", "b-1", "b-2"])
  assert.equal(lc.commit(unitA), true)
  clock.advance(2000)
  assert.equal(lc.candidate("a", "idle"), null)
  assert.equal(lc.commit(unitB), true, "session b is unaffected")
})

test("a lead with a running child is not reviewed until the child settles", () => {
  const { lc } = make()
  lc.handle(created("lead"))
  lc.handle(created("child", { parentID: "lead" }))
  lc.append("lead", "assistant", "a")
  lc.append("lead", "assistant", "b")
  lc.append("lead", "assistant", "c")

  lc.handle(execution("child", "started"))
  assert.equal(lc.candidate("lead", "idle"), null, "child still running")

  const actions = lc.handle(execution("child", "succeeded"))
  assert.equal(actions.length, 1)
  assert.equal(actions[0].sessionID, "lead")
})

test("threshold triggers count root user messages only", () => {
  const { lc } = make()
  lc.handle(created("s"))
  lc.handle(user("s", "u1"))
  assert.equal(lc.candidate("s", "threshold"), null)
  lc.handle(user("s", "u2"))
  const unit = lc.candidate("s", "threshold")
  assert.ok(unit, `threshold ${THRESHOLD_DEFAULT} default overridden to 2`)
  assert.equal(lc.commit(unit), true)
  assert.equal(lc.candidate("s", "threshold"), null, "counter consumed")
})

test("a forked session does not re-review the copied history before compaction", () => {
  const { lc, clock } = make()
  lc.handle(created("origin"))
  lc.handle(created("fork", { parentID: "origin" }))
  lc.handle({ type: "session.forked", data: { sessionID: "fork", parentID: "origin", boundary: { type: "through", messageID: "m" } } })
  assert.equal(lc.state("fork").isFork, true)
  assert.equal(lc.rootOf("fork"), "fork")

  lc.append("fork", "assistant", "copied")
  assert.equal(lc.state("fork").buffer.length, 0, "pre-compaction fork history is skipped")

  clock.advance(2000)
  lc.handle(compaction("fork", 1))
  lc.append("fork", "assistant", "new work")
  assert.equal(lc.state("fork").buffer.length, 1)
})

test("LRU eviction keeps a lead over its child", () => {
  const { lc } = make({ maxSessions: 2 })
  lc.handle(created("lead"))
  lc.handle(created("child", { parentID: "lead" }))
  lc.append("child", "assistant", "live child content")
  lc.handle(created("other"))
  assert.equal(lc.size(), 2)
  assert.ok(lc.state("lead"), "lead survived")
  assert.ok(lc.state("other"), "new session survived")
  assert.equal(lc.state("child").buffer.length, 0, "evicted child starts fresh if re-created")
})

test("a turn that arrives before session.created is folded into the root later", () => {
  const { lc } = make()
  lc.handle(created("root"))
  lc.handle(user("child", "early task"))
  assert.equal(lc.state("child").buffer.length, 1)
  lc.handle(created("child", { parentID: "root" }))
  assert.equal(lc.state("child").buffer.length, 0)
  assert.equal(lc.state("root").buffer.at(-1).content, "early task")
  assert.equal(lc.rootOf("child"), "root")
})

test("compaction for a session first seen mid-stream still opens a recall section", () => {
  const { lc } = make()
  const actions = lc.handle(compaction("late", 3))
  assert.deepEqual(actions, [{ type: "section", sessionID: "late", sequence: 3 }])
  assert.equal(lc.state("late").section, 3)
})

test("sliceHash is stable and content-sensitive", () => {
  assert.equal(sliceHash("a\nb"), sliceHash("a\nb"))
  assert.notEqual(sliceHash("a\nb"), sliceHash("a\nc"))
})

test("A14 byte ceiling caps the buffered conversation and keeps the newest turn", () => {
  const { lc } = make({ maxConversationBytes: 100 })
  lc.handle(created("root"))
  for (let i = 0; i < 8; i++) lc.append("root", "assistant", `chunk-${i}-` + "x".repeat(30))
  lc.append("root", "assistant", "NEWEST-TURN-MARKER")
  const buffer = lc.state("root").buffer
  const bytes = buffer.reduce((n, m) => n + Buffer.byteLength(m.content, "utf8"), 0)
  assert.ok(bytes <= 100, `buffer ${bytes} exceeds ceiling`)
  assert.equal(buffer.at(-1).content, "NEWEST-TURN-MARKER")
  assert.ok(!buffer.some((m) => m.content.startsWith("chunk-0-")), "oldest turns dropped")
})

test("A14 byte ceiling still bounds one oversized message", () => {
  const { lc } = make({ maxConversationBytes: 24 })
  lc.handle(created("root"))
  lc.append("root", "assistant", "x".repeat(200) + "TAIL")
  const buffer = lc.state("root").buffer
  assert.equal(buffer.length, 1)
  assert.ok(Buffer.byteLength(buffer[0].content, "utf8") <= 24)
  assert.ok(buffer[0].content.endsWith("TAIL"))
})
