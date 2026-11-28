# A13: OpenCode V2 / OpenChamber lifecycle

A13 binds the v2 shell to the API of the installed runtime instead of the
beta comment it was written against, and adds the lifecycle rules the shell
was missing: real parent/child relations, one review per conversation slice,
reviewer exclusion, lead bundling, compaction/restart safety and conservative
fallbacks. V1 and pi keep their behavior; the only shared-core change is an
optional, backward-compatible parameter on `createRecallHook`.

Evidence basis: `~/.opencode/bin/opencode`, `opencode v2.4.2` (ELF, Bun
single-file build, not stripped), inspected with `strings -n 6`. Quotes below
are exact substrings of that binary. This is source/runtime-binary evidence,
not a captured live event stream; see [Limits](#limits-and-open-risks).

## Verified V2 facts

| # | Fact | Binary evidence |
|---|---|---|
| 1 | `Session.Info` carries `parentID`, `fork`, `location`, `subpath`, `agent`, `title`, `metadata` | `ik=H({id:oH,parentID:oH.pipe(g),fork:H({sessionID:oH,boundary:a}).pipe(g),projectID:Zn,agent:Bp.pipe(g),...title:t.pipe(g),location:mn,subpath:Fr.pipe(g),...}).annotate({identifier:"Session.Info"})` |
| 2 | `session.created` (native bus) is flat and includes `parentID`, `subpath`, `title`, `agent` | `OV=Li({type:"session.created",...o,schema:{...e,projectID:Zn,location:mn,subpath:Fr.pipe(g),parentID:hi.pipe(g),slug:t,title:t.pipe(g),agent:Bp.pipe(g),model:e$.pipe(g),...}` with `e={sessionID:hi}` |
| 3 | A second, V1-compat `session.created` nests the same fields in `info` | `p={Created:Li({type:"session.created",...l,schema:{sessionID:hi,info:d}})` and `d=H({id:hi,...parentID:g(hi),...}).annotate({identifier:"SessionV1.Info"})` |
| 4 | `session.deleted` carries only `sessionID` | `$k=Li({type:"session.deleted",durable:{aggregate:"sessionID",version:2},schema:e})` with `e={sessionID:hi}` |
| 5 | `session.forked` is a lineage event with `parentID` and a boundary | `hce=Li({type:"session.forked",durable:{aggregate:"sessionID",version:2},schema:{...e,parentID:hi,boundary:zxe,instructions:Vxe.pipe(g),instructionEntries:Jxe.pipe(g)}})` |
| 6 | Compaction has started/delta/ended/failed; ended carries the summary text | `s.Ended=Li({type:"session.compaction.ended",...o,schema:{...e,reason:s.Started.data.fields.reason,model:JV.fields.model,native:JV.fields.native,text:t,cost:JV.fields.cost,tokens:JV.fields.tokens}})` |
| 7 | Durable events carry `durable.{aggregateID, seq, version}`; `seq` is per aggregate and monotone | `l=H({aggregateID:t,seq:dj,version:pHe})`; the `Li` builder attaches `{aggregateID, seq, version}` from the event's `durable` declaration; `Event.Seq` is a non-negative integer |
| 8 | Aborts distinguish user, shutdown, superseded and inactivity | `session.execution.interrupted",...o,schema:{...e,reason:J(["user","shutdown","superseded","inactivity"])}` |
| 9 | Inbox items are typed; only `user` is a human turn | `H({type:z("user"),...})`, `H({type:z("synthetic"),...})`, `H({type:z("compaction"),...})`, `H({type:z("move"),...})`; envelope `f={...e,inboxID:Yt}` |
| 10 | `session.idle` has no more than a session ID | `type:"session.idle",schema:{sessionID:hi}` |
| 11 | Child sessions are created at the parent's location and report back to it | tool description: "Creates a child session at the parent's location. Each time the child finishes running, it sends its last reply to the parent as a `<background-result kind=\"subagent\">` message and wakes the parent" |
| 12 | Root-only listing is a supported filter, but it needs a server call | `parentID?: string | "null"` Filter by parent session. Use null to return only root sessions. |
| 13 | Plugin context exposes `event.subscribe({types})`, `session.hook(name, fn)`, `session.list/get/create/remove`, `worktree.transform`, `location {directory}` | `te={app:e.app,location:e.location,options:e.options,...session:{hook:(s,r,t)=>...,list:...,create:...,get:...,remove:...,...},...worktree:{transform:...}}` |
| 14 | Hooks exist for `context`, `compaction`, `generate`, `title` (also `evaluate`, `fork`, `prompt`, `retry`) | `hook("context"`, `hook("compaction"`, `hook("generate"`, `hook("title"` occurrences in `session.hook` wiring |
| 15 | Unknown subscription types are dropped with a warning, so a narrow type list is safe | `ignoring unknown event types` |
| 16 | Worktrees are a project-level concept; a session records `location` + `subpath` | Project fields `worktree`, `sandboxes`; table `worktree (project_id, directory, strategy)`; `Location.Ref = {directory, workspaceID?}` |
| 17 | There is no Lead/Goal hierarchy API. Goals are a per-session built-in plugin with storage/RPC only | `Goal.State = {id,objective,status:active|paused|complete,...,updatedAt}`; storage key `D$="session:"`; `rpc.register` + `events.emit("changed")`; no `lead` identifier exists in the binary |

Consequences recorded in code:

- `createdInfo()` reads `parentID` from both `data.parentID` and
  `data.info.parentID`. Reading one shape only would silently lose the
  relation on the other.
- `durable.seq` is the section identity. A replayed or out-of-order compaction
  is ignored because the sequence is monotone per aggregate.
- There is no Lead field to read. "Lead" in this repository means a root
  session with tracked children; the hierarchy is derived from `parentID`
  only, never from titles, locations or a guessed convention. Goal state is
  not readable by third-party plugins, so it is not used.

## Review unit and dedupe

A review unit is a **root session** (the top of a known `parentID` chain) plus
everything its children produced since the last review. Children never spawn
their own review.

| Trigger | Scope | Key | Rule |
|---|---|---|---|
| threshold | root buffer | root session | `review_threshold` counts **root user messages**; a subagent task prompt does not advance it |
| idle | root buffer | root session | > 2 buffered turns, `idle_cooldown_ms` elapsed, `session_review_on_idle` enabled, and no child of the root is still running |
| duplicate inbox delivery | one turn | `sessionID + inboxID` | `session.inbox.enqueued` repeated with the same `inboxID` is appended once |
| duplicate review slice | one review | `sessionID + section + FNV-1a(consumed turns)` | one slice is evaluated at most once, in memory and across restarts |
| replay after restart | one review | checkpoint `$AUTOLEARN_HOME/.v2-lifecycle.json` | restores the last section and its digests; buffers are not persisted |
| compaction | section boundary | `durable.seq` | advances the section; equal/older sequences are ignored |
| reviewer/curator | whole subtree | agent `autolearn-reviewer`, exact titles, or an ancestor with either | excluded before buffering; buffered content is dropped |
| fork | lineage copy | `session.forked` | not bundled into the origin; its pre-compaction transcript is skipped as copied history |

The digest deliberately includes the section, so identical text after a real
compaction is a new slice. Without a compaction, the same consumed slice is
never reviewed again even if a second trigger fires or the service restarts
between the trigger and the next event.

The previous global content hash and `min_interval_ms` gates remain the
machine-wide backstop; the new key is the per-session guarantee.

## Fallback matrix

| Situation | Behavior |
|---|---|
| `parentID` absent | session is its own root; reviewed normally |
| `parentID` points to a session never observed | **no invented hierarchy**; the session is its own root. The chain is not reconstructed with `session.list` because that would add a blocking server call on the event path |
| child of a reviewer/curator | excluded through the ancestor walk |
| reviewer detected only at `session.step.started` | buffered content is dropped at that moment |
| event shape unknown or missing | ignored; `handle()` never throws, awaits or blocks |
| checkpoint missing/corrupt | fresh process state; worst case one duplicate review |
| checkpoint full | bounded to 1024 sessions and 8 digests per session |
| LRU pressure | leaves are evicted first; a parent with tracked children is never evicted before them |
| fork before first compaction | turns are not buffered (the transcript is a copy) |
| abort (`user`, `shutdown`, `superseded`) | no idle review; the buffered partial exchange is held until new content arrives. `inactivity` is a quiet moment and may review |
| lead with a running child | no idle review until the child settles; threshold review is still allowed at a completed step |

## Recall, compaction and reload (A05)

- The recall block stays transient and per section: the first model dispatch
  of a section gets it, tool continuations and later turns do not.
- `session.compaction.ended` calls `recall.endSection(sid, durable.seq)`.
- The shell persists only the last seen sequence per session in
  `$AUTOLEARN_HOME/.v2-recall.json`. `started` is deliberately **not**
  persisted: after a service restart the next dispatch must receive the block
  again (recall is transient and the previous copy is not in the transcript).
- On restart, a replayed compaction event with the same sequence is ignored
  instead of resetting the section into a second injection. A genuinely newer
  compaction still opens a new section.
- Local-memory mode still composes `memory.context.md`; the LiteLLM hook is
  untouched otherwise. V1 and pi neither read nor write the new checkpoint
  files.

## V1 and pi

No behavior change: the v2 lifecycle module is only imported by
`plugin/autolearn-v2.js`; `createRecallHook` gained optional `sections` and
`persist` parameters whose defaults reproduce the old in-memory behavior.
V1 keeps its primary-instance guard and exit reviews, pi keeps its
`--no-session` reviews. The wrapper, throttles, curator trigger and skill
sync are shared and unchanged.

## Limits and open risks

- The evidence is binary string inspection, not a captured event envelope.
  The `durable.seq` field name and the order `session.text.ended` →
  `session.step.ended` → execution end are inferred from the runtime code and
  covered by synthetic tests only. A staging capture should confirm both.
- Parent resolution uses only observed `session.created`/`session.forked`
  events. A session created before plugin load (or before a restart) has no
  known parent and is reviewed as its own unit; the chain is not rebuilt from
  the session list.
- A forked session's genuinely new pre-compaction work is skipped together
  with the copied history. This trades recall for avoiding a double
  evaluation of the same transcript.
- The review `project` label is still the location basename, so two worktrees
  of one repository appear under different labels. Set `options.project` on
  the plugin entry to share a stable project label; recall lanes remain
  location-scoped by A05.
- The reviewer title set is exact (`autolearn review`, `autolearn exit
  review`); a renamed review session is only excluded by its agent.
- Two plugin instances in different locations can still race on the same
  slice only if they observe the same session, which the location-scoped
  stream prevents; cross-device concurrency is out of scope.
- Goals are not a hierarchy and cannot be read by the plugin; no review
  behavior depends on them.

## A14 handoff

Status after A14: items 1–4 are implemented; item 5 remains staging work.

1. Per-session/per-day slice accounting is in the local `.review_ledger.jsonl`
   (project, hashed location, message/byte/token counts, UTC day). The daily
   cap is global plus a per-location cap in LiteLLM mode; local mode keeps the
   global-only cap.
2. The buffer now has an optional UTF-8 byte ceiling
   (`maxConversationBytes`, derived from `max_review_tokens × 4` in LiteLLM
   mode). The oldest turns are dropped before the prompt is built, and the
   review prompt itself is truncated to the same ceiling with the newest turns
   kept.
3. `.v2-lifecycle.json` and `.v2-recall.json` are in
   `autolearn.LOCAL_ONLY_FILES`; `sync_files()` fails closed if that set ever
   overlaps `SYNC_FILES`, so neither can enter the encrypted sync.
4. The shell subscribes with an explicit `SUBSCRIBED_EVENT_TYPES` list
   covering only the session/execution types the lifecycle handles.
5. Verify the real event envelope (`durable.seq`, ordering, V1-compat vs
   native `session.created`) in staging and turn the synthetic assumptions
   into fixtures. Also confirm the live budget refresh cadence (A14 refreshes
   asynchronously at session creation and after a spawn).
