import assert from "node:assert/strict"
import test from "node:test"
import { createRecallHook, MEMORY_FILE, recallProject } from "./autolearn-core.mjs"

function request(sessionID = "session-a", agent = "build") {
  const local = "# Autolearn Memory\n\n<!-- Managed by autolearn. -->\n\nLocal-only record"
  return {
    sessionID, agent,
    system: [{
      type: "text", text: `Other instruction\n${local}`,
      metadata: { experimental: { instructions: [{ key: MEMORY_FILE, text: local }] } },
    }],
    messages: [{ role: "user", content: [{ type: "text", text: "Compiler settings" }] }],
  }
}

test("recall injects exactly once per session section and strips carried local instructions", async () => {
  const calls = []
  const hook = createRecallHook({
    backend: "litellm", project: "work",
    fetchContext: async call => {
      calls.push(call)
      return { ok: true, text: "Remote-only record" }
    },
  })
  const first = request()
  const continuation = request()
  await Promise.all([hook.context(first), hook.context(continuation)])
  assert.deepEqual(first.system.map(part => part.text), ["Other instruction\n", "Remote-only record"])
  assert.deepEqual(continuation.system.map(part => part.text), ["Other instruction\n"])
  assert.deepEqual(calls, [{ project: "work", session: "session-a", text: "Compiler settings" }])

  const otherSession = request("session-b")
  await hook.context(otherSession)
  assert.equal(otherSession.system.length, 2)
  hook.endSection("session-a", 42)
  const afterCompaction = request()
  await hook.context(afterCompaction)
  assert.equal(afterCompaction.system.length, 2)
  hook.endSection("session-a", 42)
  hook.endSection("session-a", 41)
  await hook.context(request("session-a"))
  assert.equal(calls.length, 3)

  const reviewer = request("reviewer-session", "autolearn-reviewer")
  await hook.context(reviewer)
  assert.deepEqual(reviewer.system.map(part => part.text), ["Other instruction\n"])
  assert.equal(calls.length, 3)
})

test("compaction during recall cannot publish an older result into the new section", async () => {
  let resolve
  const hook = createRecallHook({
    backend: "litellm", project: "work",
    fetchContext: () => new Promise(done => { resolve = done }),
  })
  const old = request()
  const pending = hook.context(old)
  hook.endSection("session-a", 42)
  resolve({ ok: true, text: "Old result" })
  await pending
  assert.equal(old.system.length, 1)
})

test("remote failure and empty stale cache are explicit and never load local memory", async () => {
  const warn = console.warn
  const warnings = []
  try {
    console.warn = message => warnings.push(message)
    const missing = createRecallHook({
      backend: "litellm", project: undefined,
      fetchContext: async () => assert.fail("Missing project should not fetch"),
    })
    const failed = request()
    await missing.context(failed)
    assert.match(failed.system.at(-1).text, /unavailable/)
    assert.equal(warnings.length, 1)

    const stale = createRecallHook({
      backend: "litellm", project: "work",
      fetchContext: async () => ({ ok: true, stale: true, text: "" }),
    })
    const cached = request()
    await stale.context(cached)
    assert.match(cached.system.at(-1).text, /STALE CACHE/)
    assert.equal(cached.system[0].text, "Other instruction\n")
  } finally {
    console.warn = warn
  }
})

test("recall project selection separates locations with the same basename", () => {
  assert.notEqual(recallProject("/first/project"), recallProject("/second/project"))
  assert.match(recallProject("/first/project"), /^location-[a-f0-9]{64}$/)
  assert.equal(recallProject("/first/project", "explicit-work"), "explicit-work")
  assert.equal(recallProject("/first/project", "global"), undefined)
  assert.equal(recallProject("/first/project", "/raw/path"), undefined)
  assert.equal(recallProject(undefined), undefined)
})
