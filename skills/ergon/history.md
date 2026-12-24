# History

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

## History: `<state>/runs/history.jsonl`

One JSON object per line, appended as things happen, gitignored with `runs/`. Every row has `at`
(ISO-8601 local time with offset, to the second), `task` (`T-NNN`, or null for an epic's own
events), `epic` (`E-NNN` or null) and `event`. Paths (`log`, `worktree`) are relative to the main
checkout. Each row is one `write()` on an `O_APPEND` descriptor under an `flock` on the file itself,
so parallel workers, dispatch runs and terminals never interleave rows. A row that can't be written
prints a warning; the command goes on. Rows are never rewritten, and fields are only ever added: a
reader skips events and fields it doesn't know. `ergon stats` still counts from the run files, so
runs from before the history count too. It's a record, not a gate, with one exception that only
narrows: the weakening check counts a `touches:` entry, a `harden:` id or a `suppress_ok:` file only
if an `approved` (or the first `dispatched`) row since the last approval recorded it. The guard
refuses agent edits and shell writes to `runs/`, so a worker can't forge a round or a verdict by
tool call, but like every guard that's a speed bump: anything that can write to `runs/` could append
a row, so an `approved` row is no proof of approval (the task file's `approved:` stamp and the
commits are).

- **`created`**: when `new`, `import`, a worker's FOUND line, a worker's `RESULT: blocked` (the
  human task), a breakdown, `ergon learn`. Fields beyond at / task / epic: `title`, `tier` (not for
  an epic), `source`, `by`: `new` / `import` / `found` / `blocked` / `breakdown` / `learn`
- **`breakdown`**: when a breakdown ran, from dispatch or `ergon breakdown` (`task` is null). Fields
  beyond at / task / epic: `by`: `dispatch` / `breakdown`, `verdict` (`done` / `blocked`), `reason`
  (null when done), `cost`, `seconds`, `log`, `session`, `filed` (the IDs it proposed), `refused`
  (`block N: <why>` per refused block)
- **`approved`**: when `approve`, `review -i`; dispatch filing a FOUND follow-up, or diagnose filing
  a fix, approved by inheritance. Fields beyond at / task / epic: `by`, `tier`; for a follow-up `by`
  is `auto`, plus `category`, `parent` (the task that found it), `root` (the human-approved task its
  chain starts from) and `depth` (1 for a follow-up of `root`), and in a signed mode `delegated` (the
  category the parent's `follow_ups:` delegated) and `parent_digest` (the parent's signed brief
  digest); a task's `touches`, `harden` and
  `suppress_ok` as approved (what the weakening check counts), and its brief `digest` (what a
  diagnosis's retry checks); `ratified: true` when a human approved a done or dropped task after
  the fact
- **`rejected`**: when `reject`, `review -i`. Fields beyond at / task / epic: `by`, `reason`, `from`
  → `to`: `proposed` → `dropped` (a task, or an epic's brief: the row's `task` is null) or `review`
  → `ready`; `released` (the retried tasks whose `depends:` dropped this question, T-361)
- **`held`**: when dispatch holds a task behind a running one (once per blocker per run). Fields
  beyond at / task / epic: `behind`, `touches` (the shared paths), `why` (which case held it)
- **`conflict`**: when a finished branch won't merge cleanly into its base or a companion's trunk
  (one row per conflicted repo; only with `conflict_rounds` above 0), or a complete epic's branch
  won't merge into the trunk and its resolver runs (`task` null; `finish --resolve`, or dispatch).
  Fields beyond at / task / epic: `files`, `base`, `companion` (its name, or null for the task's own
  repo), `round` (the worker round that resolves it; when none may, `blocked` follows)
- **`merged_base`**: when dispatch (or `accept`) merges a base that moved, and merges cleanly, into
  `task/<ID>` before running the gates on the merge (one row per repo). Fields beyond at / task /
  epic: `base`, `tip` (the base's, as merged), `fork` (the merge-base before it), `branch`,
  `companion` (its name, or null for the task's own repo), `commit` (the merge commit), `round` (the
  pass, 1 to `remerge_rounds`), `by`: `dispatch` or `accept`
- **`dispatched`**: when a worker launches (status `doing`), or a fix or conflict round starts a
  fresh one. Fields beyond at / task / epic: `tier`, `model`, `base`, `branch`, `worktree`,
  `companions`; at launch `touches`, `harden`, `suppress_ok` and `digest` (stand in for the approved
  ones when no `approved` row recorded them); on a fix or conflict round also `round`,
  `fresh_because`, and `after: "conflict"` on a conflict round or `"until_done"` on an
  `--until-done` round or `"quit"` on a quit round; `answered: true` when it carries a human's answer; `beside` and
  `beside_touches` (running task ids it shares paths with, and the paths) when it launched beside
  such tasks under `overlap`; `after: "limit"` and `step` when it restarts a task the usage limit
  stopped, or `after: "outage"` when it restarts one an API outage stopped (`offline`).
  `requested_effort` is the selected task or tier level when set. `effective_effort` is the
  level the adapter verified before the worker call. When the provider chooses the level, it may
  first report the value after the turn. See `worker_end` for that value.
- **`dispatch_claimed`**: records the dispatch PID and worktree before the explicit effort
  check. The `dispatched` row follows when the adapter verifies the launch.
- **`resumed`**: when a fix or conflict round, a launch carrying an answer, or a restart after the
  usage limit resumes the worker's own session. Fields beyond at / task / epic: `session`, `round`
  (fix, conflict, quit and until-done rounds), `tier`, `after`: `"answer"` (an answer), `"conflict"` (a
  conflict round), `"until_done"` (an `--until-done` round), `"quit"` (a quit round after a worker's own block), `"limit"` (after the usage limit's
  reset, with `step`) or `"outage"` (after an API outage, with `step`)
- **`worker_end`**: when a worker run ends, each run of an escalation and each fix round included,
  and an epic's resolver (`task` null, `after: "conflict"`). Fields beyond at / task / epic: `tier`,
  `verdict` (`done` / `blocked` / `asking` / `limited` / `offline`, the last when an API outage
  stopped the run), `reason`, `session`, `cost`, `seconds`, `log`, `requested_effort` when set,
  and `effective_effort` when known. A fix round also has `round` and
  `after`: what sent it back (`review`, `verify`, `weaken`, `prove`, `harden`, `evidence`,
  `until_done`, `quit`, or `limit` or `outage` for the restart after the usage limit or an API outage)
- **`decided`**: when a worker run ended with `DECIDED:` lines (none: no row). Fields beyond at /
  task / epic: `decisions`: `[{what, why, evidence}]`, `log`; on a fix round also `round`
- **`escalated`**: when `--escalate` retries a tier up. Fields beyond at / task / epic: `from`,
  `to`, `model`, `reason` (why the lower tier blocked)
- **`verify`**: when a gate ran (the weakening check only records a veto). Fields beyond at / task /
  epic: `ok`, `cmd`, `layer` (`weaken`, `static` or `runtime`), `seconds`, `log` (null on a pass and
  for `weaken`), `exit` (on a fail of a command; null on a timeout), `findings` (`weaken`: one line
  per file), `merged: true` on a row of a pass on a merge with a moved base (after `merged_base`).
  `seconds` leaves out any wait for a `[gates] jobs` slot. `waited` holds that wait, in seconds,
  and is set only when there was one. The `harden` and `prove` rows do the same
- **`harden`**: when a harden task's proof replayed its incidents (after its gates passed). Fields
  beyond at / task / epic: `ok`, `layer`, `cmd`, `incidents`, `caught`, `missed`, `stale` (couldn't
  be replayed both ways), `base_ok` (the base with only the check is green), `via` (incident → `its
  patch` or `its reproduction <path>`, `(3-way)` when merged), `kept` (each other reproduction kept
  on the base that was replayed → `caught`, `missed`, `stale` or `inconclusive`; empty when its own
  proof failed first), `kept_why` (id → why, for `stale` and `inconclusive`), `seconds`, `log`,
  `round`
- **`incident`**: when a layer above static caught a mistake (a red runtime gate, a review `fail`, a
  weakening veto, a human `reject` from review) and dispatch or reject kept it. Fields beyond at /
  task / epic: `layer` (`runtime`, `review`, `weaken` or `reject`), `reason`, `patch` and `meta`
  (the saved diff and its JSON, paths relative to the main checkout), `tier`
- **`prove`**: when the red-on-base proof ran the runtime gate on the base with the branch's test
  files, or a worker waived it. Fields beyond at / task / epic: `ok` (true: red on the base, proved;
  false: green or timed out; null on a waiver), `cmd`, `files` (the overlaid test files, first 20),
  `nfiles`, `exit`, `seconds`, `log`, `round`; on a waiver only `waived` (the worker's `outside:`
  reason) and `round`. A branch that changes only test files skips the proof and writes the same
  row with `waived: "skipped: the branch changes only test files"` (`round` only when set)
- **`guard`**: when `ergon hook guard` refused a tool call (`task` from the worktree's `task/<ID>`
  branch, else null). Fields beyond at / task / epic: `tool`, `reason` (first 200 chars of the
  refusal), `worker` (true under `--worker`)
- **`review`**: when the reviewer ran. Fields beyond at / task / epic: `verdict` (`pass` / `fail`,
  or `limited` when the usage limit stopped it), `reviewer` (its tier), `tier` (the worker's),
  `reason` (null on a pass), `cost`, `seconds` (the reviewer's), `log`; on a `fail` also `repro`:
  `cmd` (the reviewer's REPRO command, null for `none` or none given), `exit` (null on a timeout or
  no run), `seconds`, `log` (the rerun's output), `kept` (true: it exited non-zero, so the fail went
  to a fix round; false: it didn't, or there was no REPRO, so the task blocked; null for `REPRO:
  none`, with the rule in `none`), `sandbox` (on a rerun: `sandbox-exec` or `bwrap`, what it ran
  under; null when none would start)
- **`review_hold`**: when the gate passed but the task waits for a human (status `review`). Fields
  beyond at / task / epic: `base`, `branch`
- **`question`**: when a worker ended `RESULT: asking`: the task went `blocked`, waiting on an
  answer. Fields beyond at / task / epic: `questions`: `[{text, options}]`, `session`, `log`, `tier`
- **`limited`**: when the usage limit stopped a worker or reviewer: the task went `blocked` with a
  `limited:` mark. Fields beyond at / task / epic: `resets_at` (epoch seconds), `step` (`worker`,
  `fix N`, `verify N`, `conflict N` or `review`), `session`, `log`, `tier` (the one working it,
  after an escalation the higher), `text` (the limit's message), `kind` and `fixing` (what a round
  was fixing), `found`, `evidence` and `decided` (the run's FOUND, EVIDENCE and DECIDED lines so
  far, carried to the restart), `escalated` (why the lower tier blocked, after an escalation)
- **`window_call`**: two rows for each provider call that the percentage cap holds. The first row is
  written at launch and holds the points left. The second is written when the call ends. `task` and
  `epic` name what the call was for. A call for several tasks, such as a prep batch, names neither.
  Rows from before T-820 name neither too. Fields: `call` (one id for both rows), `provider`, `kind`,
  `model`, `started`, `before` (each window's `used` and `reset`), `points` (per window: held at
  launch, used at the end). The first row also has `pid` and `deadline`. The second has `ended`,
  `after` and `unmeasured`. A restarted dispatch reads these rows to keep the rolling cap.
  - `kind`: `worker`, `fix` (a fix, verify or conflict round), `review`, `diagnose`, `breakdown`,
    `resolve` (an epic's resolver), `prep` or `learn`. A call that nothing tags has its runner's
    kind: `worker`, `reviewer`, `breakdown`, `diagnose`, `reader` or `helper`.
  - `model`: the model that the call launched with. A Claude alias reads as its model ID, such as
    `claude-opus-5-5` for `opus`. When the launch names no model, the model the CLI reports. Else
    `unknown`. A Claude call's subagents never add a model: all its points go to this one.
  - `started` and `ended`: epoch seconds of the before-reading and of the end. Calls that overlap
    count the same usage more than once. That happens only with `budget_cap = "off"` (T-789).
  - `unmeasured`: the windows that reset during the call or have no second reading. Each counts as
    100 points for the cap. That is a worst case, not usage. The exception is a call that starts an
    idle window: it pays what it used.
  - `budget.usage()` sums the second rows by task or epic, provider and model, and `ergon show`
    prints the sums. An unmeasured window adds no points. Overlapping calls count as `shared`. A
    reading covers the whole plan, so other use of the plan during the call is in its points. A
    Claude point and a Codex point are different amounts, so the sums of two providers never add up.
- **`offline`**: when an API outage stopped a worker, fix or conflict round, or reviewer: dispatch
  couldn't reach the API (or held the step back during the outage pause). The task goes back to
  `ready` with no fault, no human task and no round used; its worktree, branch and `approved:`
  stay. Fields beyond at / task / epic: `step` (as on `limited`), `session`, `log`, `tier`, `text`
  (what failed to reach the API), `kind`, `fixing`, `found`, `evidence`, `decided`, `escalated`,
  `rnd`, `vfixes`, `vetoes`, `gate_fails`, and `conflict` on a conflict round. The next launch
  restarts the step with `after: "outage"`; a re-approval or a status a human sets retires the row
- **`answered`**: when `answer`, or `a` in `review -i`: a human's answer to the questions (the task
  goes `ready`). Fields beyond at / task / epic: `by`, `answer`, `session` (the one the next
  dispatch resumes)
- **`chosen`**: when `choose`, or `c` in `review -i`: a human picked one of a proposed task's
  options. Fields beyond at / task / epic: `by`, `option` (the number, or `own`), `text` (the
  option's text, or the human's own)
- **`accepted`**: when `accept`, before it lands the branch. Fields beyond at / task / epic: `by`
- **`gitlink_bump`**: when dispatch (or `accept`) commits a nested repo's gitlink at its `task/<ID>`
  tip in the task worktree, after a merge pass or conflict round moved that tip. Fields beyond at /
  task / epic: `path`, `tip` (the nested commit), `branch`, `commit` (the bump), `by`: `dispatch` or
  `accept`
- **`landed`**: when the branch merged into its base (status `done` follows). Fields beyond at /
  task / epic: `base`, `branch`, `commit` (the base's new tip), `accepted_by` (null unless
  `accept`), `companions`: `[{name, trunk, commit}]`
- **`blocked`**: when the task went `blocked`, from dispatch or a failed `accept`. Fields beyond at
  / task / epic: `id` (a random hex that names this block, which `diagnose` matches by as
  `block_id`; an `at` can be shared by two blocks in one second), `reason`, `log`, `session`,
  `asked` (the worker itself said blocked), `gate` (the layer, when a red gate blocked it).
  In shared mode, dispatch also records `state_parent`, the state branch tip before its block commit.
  Release uses that field to match the local history row to the current block.
- **`diagnosed`**: when `ergon diagnose` wrote a blocked task's diagnosis to its Notes. Fields
  beyond at / task / epic: `block` (the `at` of the `blocked` row it read), `block_id` (its `id`,
  when the row has one), `diagnosis`, `next` (`fix` / `retry` / `replan` / `close` /
  `none`), `note` (retry's cause, replan's note, or a close's `done — <evidence>`), `task_block` (for `fix` or `replan`: the checked TASK block's `title`, `tier`,
  `tier_why`, `category`, `touches`, `depends`, `what`, `done_when`, `options`, `notes`, `commands`), `warning`
  (why `next` is `none`), `cost`, `seconds`, `log`, `session`, `where` (`worktree` / `main
  checkout`)
- **`diagnosis_next`**: when `ergon diagnose` acted on a diagnosis's NEXT (or refused to). Fields
  beyond at / task / epic: `step` (`fix` / `retry` / `replan` / `close`; `none` when the once-only rule
  stopped it; `error` if it crashed), `block`, `block_id` (its `id`, when the row has one),
  `reason_key` (the block's reason as the once-only rule compares it), `wanted` (NEXT, when `step`
  is `none` or `error`), `filed` and `status` (the task a fix or replan filed, and its status),
  `not_auto` (why a fix isn't ready by inheritance), `moved` (true when a retry moved the task to
  ready), `human` (the proposed human task its block filed, which the retried task still waits on,
  or which a close suggestion names), `as` and `evidence` (a close suggestion: `done` or `dropped`,
  and why),
  `gate` (`{layer, green}` when a red gate was rerun on a clean base), `refused` (why the step
  wasn't taken, a second retry since the task's approval included), `error`
- **`diagnose_failed`**: when `ergon diagnose` ran but wrote nothing (no DIAGNOSIS line, output that
  isn't JSON, an error, a checkout that changed). Fields beyond at / task / epic: `block`,
  `block_id` (its `id`, when the row has one), `reason`, `cost`, `seconds`, `log`, `session`
- **`closed`**: when `close`. Fields beyond at / task / epic: `by`, `as`, `reason`
- **`closed_while_running`**: when a dispatch run, about to land or settle its task under the state
  lock, found a human had closed it meanwhile, and ended without landing or writing anything to
  it. Fields beyond at / task / epic: `status` (`done` or `dropped`, as the human closed it),
  `verdict` (what the run had reached: `done`, `review`, `blocked`, `asking` or `limited`),
  `reason`, `branch` (kept), `base`, `log`, `session`
- **`status`**: when `set` changes a task's or epic's status. Fields beyond at / task / epic are
  `from`, `to`, `by` (git `user.name`) and `agent` (true if `CLAUDECODE` or `AI_AGENT` is set).
  The `agent` field is a hint that the move came from an agent shell.
  A diagnosis's retry also records this row with `by: diagnose`. When a dispatch scan releases a
  blocked task because its dependencies are done, it writes `from: blocked`, `to: ready` and
  `by: dispatch`. The release has no `diagnosis_next` row and uses no retry.
- **`window`**: when a dispatch run ended and both probes read the 5-hour window (`task` and `epic`
  are null). Fields beyond at / task / epic: `before`, `after` (utilization, 0..1), `resets_at`
  (epoch seconds), `cost` (the run's workers, reviewers and probes, USD), `same` (false if the
  window reset in between: no rate from it); when both probes read the weekly window too,
  `week_before`, `week_after`, `week_resets_at` and `week_same`, the same for it
- **`slept`**: when a dispatch run's loop found a wall-clock gap between two passes beyond its
  threshold (`SLEEP_FACTOR` × the interval, at least `SLEEP_FLOOR`: the machine slept or stalled), so
  it scans at once (`task` and `epic` are null). Fields beyond at / task / epic:
  `start` and `end` (ISO-8601 local time, as `at`: the last loop pass and the wake-up), `seconds`
  (the whole gap, whole seconds)
- **`epic_finished`**: when the epic merged into the trunk and closed (`task` is null). Fields
  beyond at / task / epic: `branch`, `commit` (the merge commit; both null if it never had a branch)
- In the `graded`, `prepped`, `filled`, `tagged` and `learned` rows, a model is the exact model
  that the helper launches. A failed lookup of a Claude alias keeps the alias. Older rows can name
  a family, and `graded`, `filled` and `tagged` rows had no `provider`.
- **`graded`**: when `ergon grade` wrote cost-of-delay grades (`task` is null). Fields beyond at /
  task / epic: `tasks` (the IDs it wrote), `provider`, `model`, `cost`, `dropped` (comparison
  replies it threw away)
- **`prepped`**: when `ergon prep`, from the CLI or dispatch, ran at least one step (`task` is null).
  Fields beyond at / task / epic: `models` ({step: model}), `providers` ({step: provider}), `cost`,
  `steps` ({step: cost}). Rows from before T-873 have no `providers`
- **`filled`**: when `ergon fill` wrote blank parts of proposed briefs (`task` is null). Fields
  beyond at / task / epic: `tasks` ({ID: [parts written]}), `provider`, `model`, `cost`, `dropped`
  (reply entries for tasks it wasn't asked about)
- **`tagged`**: when `ergon tag` wrote `concepts:` from the concept map (`task` is null). Fields
  beyond at / task / epic: `tasks` ({ID: [component ids written]}), `provider`, `model`, `cost`,
  `dropped` (reply entries it threw away: ids not in the map, tasks it wasn't asked about,
  malformed answers)
- **`learned`**: when `ergon learn` asked the agent, from the CLI or dispatch (`task` is null). Fields
  beyond at / task / epic: `by`: `learn` / `dispatch`, `provider`, `model`, `cost`, `ok` (the reply parsed),
  `asked` (the incident ids sent), `filed` (the IDs it proposed), `joined` (task ID → incident ids
  added to its `harden:`), `refused` and `dropped` (counts: classes refused, incident ids in the
  reply it threw away), `record`
- **`pinned`**: ergon no longer writes it, since T-782 removed `ergon pin`. Old rows stay: the command
  set or cleared a task's `pin:`. Fields beyond at / task / epic: `by`, `pin`: `first`, `last`, or
  null on a clear

`round` (2, 3, …) is on the `dispatched`, `resumed`, `worker_end`, `verify` and `review` rows of a
fix round (review round N+1 is fix round N), of an `--until-done` round (its worker rows carry
`after: "until_done"`), of a quit round (`after: "quit"`), and on the `conflict` row, the worker rows of the conflict round that
follows it and the verify and review rows after that. It numbers worker runs on the branch in order,
whatever the kind of round. A row without `round` is round 1. Other loops are to mark their rounds
the same way.

A replan records its checked human TASK block. Dispatch never runs its Commands section.

Approve on a human task with a Commands block adds two kinds of row.
A `commands` row means the block ran to its end.
Its fields beyond at / task / epic are `by`, `digest` (the brief digest it ran for) and `count` (the number of commands).
A later approve of the same brief skips the block while this row exists.
A `review` row with `kind: human-command` records each verification, with `verdict`, `reason`, `cost`, `seconds`, `log` and `by: ergon approve`.
It is not a reviewer verdict.
A pass is followed by a `closed` row.
