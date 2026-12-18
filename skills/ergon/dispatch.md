# Dispatch in full

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

Verify, review, landing, conflicts and diagnose are in `gates.md`.

## Dispatch: headless workers, one worktree each

`ergon dispatch` runs `ready`, unblocked tasks without anyone watching. Run it from the main
checkout.

```
ergon dispatch --dry-run               # what would run
ergon dispatch                         # up to 6 tasks, 3 at a time (a set-up login service runs it instead — below)
ergon dispatch --epic E-012 --tier sonnet --jobs 2 --budget 5 --budget-total 20 --budget-pct 80   # $5/worker, stop launching at 80% of $20
ergon dispatch --ids T-202,T-188
ergon dispatch --watch --budget-total 20 --interval 30   # keep running; pick up tasks you approve meanwhile
ergon dispatch --standing                # HUMAN ONLY: --watch detached from the terminal, under budget_cap and [standing]
ergon dispatch --status                  # what dispatch is doing now;  --stop (HUMAN ONLY) stops a standing one
ergon dispatch --unit launchd|systemd [--write]   # a login unit running --standing --foreground; --write (HUMAN ONLY) saves it, never loads it
ergon board / ergon review               # both start with dispatch's state line (running since HH:MM / paused until HH:MM: why / stopped: why / not running), its spend and the automatic steps' share, what's left of the cap, and the start command when stopped
```

- **Approved meanwhile:** any run, `--watch` or not, rescans every `--interval` seconds while a
  worker is running. A task you approve mid-run that shares no `touches:` path with a running task
  launches at once, beside the others (its launch line says `(approved during this run)`); one that
  overlaps is held and launches when its blocker lands (or at once beside it, within `overlap`; see
  **Overlap**). It counts toward `--max` and `--budget-total`. Without `--watch` the run still ends
  when nothing is running.
- **Drain (no `--max`, no `--watch`).** Plain `ergon dispatch` works the queue until it is empty:
  every eligible task, human-approved and auto-approved follow-ups alike (including those filed
  during the run), with no `--max` count and `follow_ups` ignored. It needs no `--budget-total`;
  with none it prints at the start that spend is uncapped, and the summary prints the total spent.
  `--budget-total`, `follow_up_depth`, `overlap`/holds, the usage-limit pause and Ctrl-C still
  apply. The run ends by itself when nothing is running and a scan finds no launchable task; a task
  held behind a running one, or `limited` before its reset, keeps it alive (it waits for the reset),
  while `blocked`, `asking`, `review` and `proposed` tasks don't. Give `--max N` for the old bounded
  run (then `follow_ups` bounds follow-ups). In every mode, when a cap (`--max`, `follow_ups`) keeps
  a ready task from launching, dispatch prints once `capped  <cap> keeps T-… from launching`, and
  `--watch` says so when only capped tasks are left. `--dry-run` prints `mode       drain` for it.
- **`--watch`** keeps the dispatcher alive, rescanning for newly `ready` tasks every `--interval`
  seconds (default 30) until the cap is reached or Ctrl-C. It requires `--budget-total`, or
  `budget_cap` in `.ergon.toml` in its place (below), and `--max` doesn't limit it unless given.
  Every Claude Code call passes `--max-budget-usd`: `--budget`, else `budget_call` from
  `.ergon.toml`, never more than what's left of the cap (the 5-hour probes pass $0.25). Codex refuses capped calls. The state
  lock is held only during a scan, so `approve` works between scans. Ctrl-C once: no new launches,
  running workers finish. Ctrl-C twice: workers are killed and their tasks marked `blocked`. A task
  the run already ran is picked up again, with no restart, when a scan finds it `ready` with
  something new since its verdict: an `answered:` mark (`ergon answer`; it resumes with the answer)
  or a `status`/`approved` history row written after it (`ergon set <ID> status=ready`, a
  re-approve). Once per such change: one that comes back with nothing new, or a blocked task nobody
  touches, isn't rerun by the same run.
- **`--standing`** (human only; an agent shell is refused) runs `--watch` detached from the terminal
  and returns: a session of its own, so it outlives the shell, its output in
  `<state>/runs/dispatch-<time>.log`. It needs `budget_cap`, refuses `--budget-total`, `--jobs`,
  `--interval` and `--budget`, and takes those from `[standing]` in `.ergon.toml` (`jobs` 3,
  `interval` 30, `budget` per call, default `budget_call`; `restarts` 5, `backoff` 10 s). One per
  checkout: a lock held for the whole run refuses a second start, naming the running one's pid and
  log. A loop that crashes (a signal, an uncaught exception) restarts after `backoff`, doubling, up
  to `restarts` crashes in a row, each written to `status.json`. `--stop` (human only) sends it
  SIGINT: running workers finish, then it exits with `status.json` saying `stopped: --stop`; a
  second `--stop` kills them. `--status` prints `status.json` and the standing pid and log.
- **Login unit.** `--unit launchd|systemd` prints a user unit running this checkout's `dispatch
  --standing --foreground` (the same lock, log, status and `--stop`, without detaching: the service
  manager detaches and restarts it on failure, not after a `--stop`). It names the absolute `ergon`
  path, the checkout as working directory and the shell's `PATH`; its install steps go to stderr.
  `--write` (human only) saves it to `~/Library/LaunchAgents` or `~/.config/systemd/user`. ergon
  never loads or starts it; the person does, by hand. Once it is loaded, a bare `ergon dispatch`
  in any checkout starts the service instead of running in the terminal (a run with shaping flags
  is a custom run and still goes in the foreground), and a `--stop` holds it only until the next
  `ergon dispatch`, which starts it again (`launchctl kickstart` / `systemctl --user start` —
  never a load: a written-but-never-loaded or unloaded unit still stays off):
  - launchd: `launchctl bootstrap gui/$(id -u)
    ~/Library/LaunchAgents/dev.ergon.dispatch.<name>.plist` (unload: `launchctl bootout gui/$(id -u)
    <same path>`)
  - systemd: `systemctl --user daemon-reload && systemctl --user enable --now
    ergon-dispatch-<name>.service` (stop: `systemctl --user disable --now …`; `loginctl
    enable-linger "$USER"` to start before login)
- **Breakdown.** Each scan (every scan with `--watch`) also breaks down every open epic whose brief
  is approved, that has no tasks at all and either has never been broken down (no `breakdown`
  history row) or has been answered since a breakdown asked: a run recorded `asked` (its Why or When
  it's done was empty), both sections are now filled, and the brief's digest (each `breakdown` row
  records the `digest` it read) differs from that of every row since the first asked one. So one
  brief is broken down again once, never in a loop; an edit that changes the brief again earns one
  more run. Not with `--ids` or `--tier`; with `--epic`, only that one. It takes a `--jobs` slot but
  isn't a launch under `--max`. Its cost counts toward `--budget-total`, and `--budget` caps the
  call. `--dry-run` lists it as `would run  breakdown E-NNN` with its estimate. It runs one read-only agent call in the main checkout.
  For Claude Code, its tools are Read, Grep and Glob, plus Bash for read-only commands only: the permission
  mode is `dontAsk` and only `git log/show/diff/grep/ls-files/blame/status`, `ergon
  show/next/check`, `ls`, `cat`, `head`, `tail`, `wc` and `grep` are allowed. The guard hook runs in
  read-only mode (`ergon hook guard --read-only`) on every tool call, so a write the allowlist lets
  through by mistake is still refused: it refuses every tool but Read, Grep and Glob, and any Bash
  that may write a file or change git state. Only read-only programs pass (git
  `log`/`show`/`diff`/`grep`/`ls-files`/`blame`/`status` and the like, ergon's read commands such as
  `show`, `next`, `check`, plus `ls`, `cat`, `grep`, `head`, `tail`, `wc`), with no redirect to a
  file, no heredoc and no variable assignment, and it fails closed (a crash refuses). Workers' guard
  is never read-only. If the checkout's `git status` (outside the state folder) changed during the
  run, nothing is filed. Its prompt holds the brief, the worker rules, the policies, the
  `[[protect]]` rules and the tasks already in the tracker. It ends with `TASK:` … `END TASK` blocks
  (title, `tier`, `tier_why`, `category` (empty reads as feature), `touches`, `depends` by the
  number of an earlier block or an existing T-NNN, `## What`, `## Done when`, `## Options`,
  optionally `## Notes`; the options are a `Crux:` line and 2 to 4 lens options, `- <lens>:
  <approach>` with `Optimizes for:`, `Gives up:` and `Regret if:` lines, in the order minimal,
  durable, operator, risk, defer, peers with none marked, within the epic's Goal and Constraints)
  and `RESULT: done`. A block with an unknown field, a tier below a `[[protect]]` minimum, an
  unknown category, a feature block with no options, an `## Options` section with recommendation
  wording, a repeated lens, a missing field, a too-short option, no Crux or an old numbered list (a
  bugfix, refactor or chore may have none), an empty What or Done when, no END TASK, or a dependency
  on a refused block is refused with a warning, never repaired. A `RESULT: blocked — <why>` (or
  `RESULT: asking`) files nothing, and dispatch doesn't run that epic's breakdown again unless it
  asked for the brief's Why or When it's done and they have been filled since (above); otherwise
  `ergon breakdown E-NNN` does. Its `QUESTION:` / `OPTIONS:` lines are kept on the history row as
  `questions` and printed one per line. An epic whose Why or When it's done is empty gets nothing
  filed even on `RESULT: done` (see Epics → tasks). In shared mode dispatch claims the breakdown
  first by pushing a `breakdown:` field on the epic (see shared mode above); a clone that finds
  another's live claim prints `claimed  breakdown E-NNN  another dispatcher holds it (…)` and leaves
  it, and the claim comes off when the run ends, so a blocked run on one clone doesn't stop another
  clone from trying once. Logs go in `<state>/runs/breakdown/`. `ergon serve`'s epic page lists the
  epic's breakdown runs (verdict, cost, time, log link, and for a run that filed nothing its reason,
  the empty sections and the questions with their suggestions), and `ergon stats` prints their runs
  and cost on a line of their own (`--epic E` limits it to that epic).
- **Per task:** a worktree at `<worktrees>/<ID>` on branch `task/<ID>`, cut from the epic branch
  (created as a ref if needed, never checked out) or from the trunk. A headless agent works the task there. The tier selects the worker CLI and model.
  Put project overrides in `.ergon/agents/`. Ergon falls back to `.claude/agents/`, then to the
  bundled worker definitions. The project's `worker_rules` file is inlined into every worker's
  prompt. So is the **policies file** (`policies` in `.ergon.toml`, default `<state>/policies.md`:
  in local mode that file is yours alone, not on the trunk; in shared mode `<state>/` shares only
  `items/` and `epics/`, so set `policies` to a trunk path such as `.ergon/policies.md` and commit
  it through code review, which `ergon sync --init`/`--join` hint at), inlined after the rules into
  worker and reviewer prompts; the reviewer is told not to raise a finding a policy settles. It is
  sreview's format: `## Stances`, then `### P-n <title>` with Why / Applies to / Examples / Decided
  `<name> <date>`. **Only a human writes it**: the interactive review (`ergon review` with its
  interactive flag) offers `p` on a task held in `review` or blocked on a review veto (prompts for
  title, why, applies-to; offers `$EDITOR` to refine), and the guard refuses agent writes to the
  file. An agent proposes one with a `POLICY: <title> — <why>` line before its RESULT line; dispatch
  records it as a note on the task. **Enforced policies retire from prompts**: when a harden task
  lands, dispatch (never a worker) appends `- **Enforced by:** <ID>` to every policy whose
  `Examples:` cite a task one of its incidents came from; worker and reviewer prompts then show that
  policy as one line (`P-n is enforced by <ID>; the gate will catch it`) instead of its body. `ergon
  check` warns, without failing, on a policy over 14 days old with no `Enforced by:` and no open
  harden task covering it: a nudge to run `learn`.
- **Companion repos.** A `[[companion]]` in `.ergon.toml` is a separate repo checked out inside this
  one (a public product repo next to a private install, say). A task whose `touches:` names it gets
  its own git worktree of that checkout, at `<task worktree>/<companion path>`, on a `task/<ID>`
  branch cut from the companion's local trunk. The worker commits there, never in the shared
  checkout; the `--worker` guard refuses edits, shell writes and mutating `git` aimed at the shared
  checkout. With `forbid_tracker_ids = true`, companion commits must not cite task IDs; the worker's
  own commit cites the task and names the companion commit. A task that doesn't name the companion
  gets no checkout of it. Tasks naming a companion with no checkout are skipped.
- **Obsidian write-back.** With `[obsidian]` `write_back = true`, dispatch runs the ticking step of
  `ergon obsidian` (not intake) once after its last worker ends and prints `Obsidian: ticked T-NNN
  in <note>` per change, `Obsidian: couldn't find T-NNN's line in <note>` for a missing line.
  `--watch` runs it after each task that lands; `--dry-run` lists what it would tick. A failure only
  prints `warning: Obsidian write-back failed: …` and changes no task status or exit code. In an
  agent shell it writes nothing. Without `write_back` it prints nothing about the vault.
- **Status is the dispatcher's.** It sets `doing` at launch. Workers never run `ergon set` (it
  refuses on a `task/` branch); they end with `RESULT: done`, `RESULT: blocked — <why>` or `RESULT:
  asking` (below). Work they find but don't do goes on `FOUND: <title> — <why>` lines before the
  RESULT line, each followed by at least one `DONE WHEN: …` line (required; repeatable, and a bare
  `DONE WHEN:` followed by `- item` lines gives one item per bullet) and optionally `TOUCHES: a, b`,
  `TIER: haiku|sonnet|opus|human — <why>` and `CATEGORY: feature|bugfix|refactor|chore` lines
  (feature: new behaviour a user would notice; bugfix: existing behaviour is wrong, security holes
  included; refactor: same behaviour, better code; chore: docs, help text, tests, config, tooling; a
  missing or unknown CATEGORY leaves `category:` empty, which reads as feature); after the run (done
  or blocked) each becomes a task (`touches`, Done when and tier from those lines, else the finder's
  tier with a `tier_why` saying to size it; same epic, `source:` the finding task), listed in the
  run summary. A feature is judged by the smallest-thing rule: if one approach meets it, the worker
  adds a `SINGLE: <why no second variant meets the rule>` line and it is filed `proposed` with that
  as its `single:` line and no `## Options`. Only when two or more variants meet it does the worker
  add a `CRUX: <what the choice turns on>` line and 2 to 4 peer `OPTION: <lens>: <approach> —
  optimizes for … — gives up … — regret if …` lines, one per lens (minimal, durable, operator, risk,
  defer; none has to be `defer`), none marked as better than the rest: it is filed with them as its
  lens-format `## Options` section (in lens order), so it can't be approved until a human chooses. A
  feature with a malformed set (recommendation wording, a repeated lens, a missing field, a
  too-short option, no crux) is still filed `proposed` with no `## Options`, and a Notes line
  `options from <finder> not filed: <each problem>`; one with an empty `SINGLE:` gets `SINGLE line
  from <finder> not filed: …`, and one with neither gets `neither a SINGLE line nor options from
  <finder>: …`. A bugfix, refactor or chore ignores `SINGLE:`, `CRUX:` and `OPTION:` lines. An
  `OPTIONS:` line belongs to the `QUESTION:` line directly before it; after a FOUND line it is
  ignored. The reviewer sees each finding's `single:` line, or its crux and options. A feature, and
  anything that misses one of the six conditions in "The one rule" (category bugfix, refactor or
  chore; tier not human; declared touches, none protected; within `follow_up_depth`; local mode; a
  non-empty Done when), is filed `proposed` and you approve it like any other (one filed with no
  Done when gets a Notes line: `ergon fill <ID>` writes one); so is everything a run files when it
  didn't finish `done` or held for `accept`. The rest is filed `ready` with an `approved: auto …`
  stamp, approved by inheritance from the finding task, and the same dispatch run picks it up at its
  next scan: an original task is complete when it and every auto-approved follow-up under it are
  closed. Follow-ups don't count toward `--max`; they do count toward `--budget-total` and its cap,
  and `follow_ups` in `.ergon.toml` (default 10) bounds how many launch in one run, the rest staying
  `ready` for the next (`--dry-run` says so, and that the `--budget-total` estimate leaves them
  out). The run summary splits what was filed into `auto-approved, worked this run` (with outcome),
  `auto-approved, left ready` and `proposed, need your approval`. A done task with open follow-ups
  (anyone whose `source:` chain leads to it, not done or dropped) reads `done, N follow-ups open` on
  the board, on its `/t/T-NNN` page (which lists them with category and status), in `ergon show` and
  in `ergon report`. A reviewer, where `review` names the tier, is shown the worker's FOUND lines
  with their categories and told to fail the branch if a non-feature follow-up is really new
  behaviour or hides security-sensitive work behind `bugfix`.
- **`--until-done N`** (default 0: a worker that stops short blocks its task, as before). This
  covers the first worker and the workers of verify, review and conflict fix rounds alike (a stopped
  fix or conflict worker is retried on the same branch, and its retry prompt carries what the round
  was fixing). A worker run that times out (at `--timeout`), errors, prints output that isn't JSON
  or ends without a `RESULT:` line runs again on the same branch, inside the same dispatch, up to N
  more rounds. Its session is resumed by the `resume_choice` rules of fix rounds, or a fresh worker
  starts with the earlier attempt's commits; the prompt says how it stopped and to carry on from
  there, and a worker that needs a decision ends with `QUESTION:` lines and `RESULT: asking`. After
  a round says done, the done checks, verify, review and conflict rounds run as usual, and their
  rounds count apart from until-done rounds. Not retried: a worker's own `RESULT: blocked` (it files
  a human task; `--escalate` covers it), `RESULT: asking`, a second Ctrl-C, the `--budget-total` cap
  (no round starts if it would cross it, as for fix rounds) and a stop by the 5-hour limit. Rounds
  out, the task blocks with each stop's reason in Notes, last first. `--dry-run` says `up to N
  until-done rounds` and counts N more worker calls per task in its estimate. A round's log is
  `<ID>-<time>-fix<N>.json`.
- **Keep-awake and low battery.** While a dispatch loop has running slots (tasks, breakdowns, learn,
  prep, diagnose), it holds the device awake: `caffeinate -i -s` on macOS, `systemd-inhibit
  --what=sleep:idle` on Linux (caffeinate first, whichever is on PATH; neither means no hold). The
  hold ends with the loop. On macOS `-s` prevents system sleep only on AC power, so closing the lid
  on battery still sleeps the Mac; the hold can't stop that. On battery discharging below 20%,
  dispatch launches nothing more and running workers finish. `status.json` then says `paused` with
  `why: battery` (no `until`), and launches resume once the battery charges or reaches 20%. The
  run's summary says `paused by low battery` and names the threshold. And while the hold is up a
  closed lid sleeps the display (`pmset displaysleepnow` whenever ioreg's `AppleClamshellState`
  reads closed, every couple of seconds) — the hold would otherwise keep the panel lit behind the
  lid; nothing dims while an external display is attached, since that's clamshell mode: a screen
  someone's watching.
- **The usage limit.** When the plan's limit (5-hour, or weekly) runs out mid-run, a worker or
  reviewer that hits it ends with the limit's message (`claude -p` reports `is_error`, a 429 and
  text like `You've hit your 5-hour limit · resets 10pm (Europe/Lisbon)`, or on older versions
  `Claude AI usage limit reached|<epoch>`; `limits.stop()` holds the patterns). Dispatch reads the
  reset from the message; failing that it asks the window probe, and failing that it tries again 30
  minutes later. It parks the task `blocked` with `limited: <reset, UTC ISO> <step>` in its
  frontmatter, where `<step>` is where it stopped: `worker` (the first worker, an answered,
  escalated or until-done one), `fix N`, `verify N` (a verify, weaken, prove, harden or evidence
  round), `conflict N` or `review`. It writes a `dispatch: limited:` note and a `limited` history
  row. No human task is filed, `--escalate` doesn't retry it, and the stop uses up no fix, verify,
  conflict or until-done round. The worktree, branch and session stay, and the call's cost still
  counts. The run then launches nothing more before the reset: workers already running finish, or
  park the same way. A plain run ends with `paused by the 5-hour limit until HH:MM: T-…`; `--watch`
  waits for the reset and goes on. Any dispatch scan at or after the reset moves a `limited` task
  back to `doing`, clears the mark and restarts that step. The recorded reset may be stale — the
  `claude` login was switched to an account with a fresh window, or the limit lifted early — so
  while anything waits on it each scan re-checks the limit with one window probe
  (`limits.active()`): a result that isn't a limit stop resumes the parked work at once, a limit
  stop waits out the fresher reset it names, and an inconclusive probe (`limit_probe = false`, no
  window, a failed call) keeps the plain wait. A worker or round resumes its session by the
  `resume_choice` rules (after a long wait usually a fresh worker on the branch, told what the round
  was fixing). A `review` stop runs the gate again, so the reviewer reruns but the worker doesn't.
  Its FOUND, EVIDENCE and DECIDED lines carry over. History records the `dispatched` row (and a
  `resumed` one) with `after: "limit"`. Before the reset, `--dry-run`, the run's skipped list and
  the board show `limited until HH:MM`. Only dispatch writes the mark: the guard refuses agent edits
  to it, `ergon set` refuses to write it or to move a `limited` task, `ergon check` fails a mark on
  a task that isn't `blocked`, and a human's close clears it. `approved:` is never touched.
- **The API outage pause.** Not a usage limit: when a worker, fix or conflict round, or reviewer
  can't reach the API at all (a call with no HTTP status and a connection failure,
  `limits.unreachable`), its task goes back to `ready`, not `blocked`. No diagnosis, no human task,
  no round used up; worktree, branch and session stay. It adds an `offline:` Notes line and records
  an `offline` history row (`after: "outage"` on the restart). The run then launches nothing that calls the API (tasks,
  rounds, review, conflict and until-done rounds, breakdown, diagnosis, prep, epic finish) until a
  probe (`limits.reachable`) gets an answer: the first probe one `--interval` later (at least 1s),
  each next wait twice the last, up to `limits.OUTAGE_MAX`. A run that starts while such a task
  waits probes before it launches. The task's next launch restarts the step it stopped at, resuming
  its session where `resume_choice` allows, else a fresh worker told to carry on.
- **Questions.** A worker that needs a decision, rather than giving up with `RESULT: blocked`, ends
  with one `QUESTION: <text>` line per question, each optionally followed by `OPTIONS: a | b | c`,
  then `RESULT: asking`. It can do this on its first run or in any fix round. Dispatch keeps the
  worktree and branch and frees the job slot. It sets the task `blocked` with `asking: <session>` in
  its frontmatter, writes a `dispatch: asking:` note with one `question:` bullet per question under
  it, and records a `question` event. No human task is filed, and `--escalate` doesn't retry it.
  `RESULT: asking` with no `QUESTION:` line blocks the task as usual. Options are `<lens>:
  <approach> — gives up <cost>` entries split on ` | `, shown in lens order (minimal, durable,
  operator, risk, defer) with none recommended; an entry with no known lens is kept and listed after
  the lensed ones. `ergon answer` takes a lens name (or your own words); an old `[options: a | b]`
  note still reads and answers by number. `ergon review`, `/review` and `/t/T-NNN` list the
  questions the same way.
  - **Answer.** `ergon answer T-NNN "<text>"`, or `ergon answer T-NNN` alone, which shows each
    question's options and takes a number or your own words. It is human only (see the rule above).
    It prints the questions and the re-plan warning, asks you to confirm, writes `answer by <name>:
    <text>` to Notes, swaps `asking:` for `answered: <session>`, sets the task `ready` and records
    an `answered` event. Nothing else in the file changes. While a task is `asking`, `ergon set`
    refuses to move it and refuses to write either mark. `ergon close` gives the question up and
    clears the mark. `ergon check` fails a task whose `asking:` isn't `blocked` or whose `answered:`
    isn't `ready`.
  - **Resume.** The next dispatch (or the next scan of one still running, `--watch` included) clears
    `answered:` at launch and resumes the worker's own session with the questions and the answer, by
    the same `resume_choice` rules as fix rounds (`review_resume_secs`, `review_resume_tokens`).
    Once the prompt cache has likely expired, which is the usual case after a human's wait, it
    starts a fresh worker on the same branch instead. The questions and answer are in its prompt,
    along with the task file and its Notes. Either way the worker is told the answer can't change
    tier, `touches:`, `accept:` or approval, and to end `RESULT: blocked — re-plan: <why>` if it
    would. From there the run goes on as usual: done checks, verify, review, landing. It may ask
    again. `--dry-run` marks such a task `resumes with your answer`, and the run summary lists every
    task waiting on you under AWAITING YOUR ANSWER.
- **Accept.** Opt-in: a task with `accept: yes`, or one matching an `[[accept]]` rule in
  `.ergon.toml` (`tiers = ["opus"]` and/or `touches = ["server/**"]`, fnmatch like `[[protect]]`; a
  rule with both needs both), doesn't land when its gate passes. Dispatch sets it `review` instead,
  notes how to accept or reject it, keeps the worktrees and branches, and lists it at the end of the
  run. `--dry-run` marks it `held for your accept`. Dispatch decides from the task as it was at
  launch, so a worker that edits its own task file can't skip the hold. After `--escalate`, the tier
  that finished counts too. `ergon accept` lands it later as dispatch would have (refusing while a
  worktree has uncommitted changes), always with a merge commit, `Merge T-NNN: <title>` plus
  `Accepted by <name> <date>`, so history keeps who accepted it. If the branch conflicts with its
  base (which moved while the task waited), nothing merges: the task goes back to `ready` with a
  Note, keeping its branch and worktree, and the next dispatch runs a conflict round on that branch,
  then verify and review, and holds it at `review` again for a fresh accept (the earlier one isn't
  carried over). If the base moved but merges cleanly, accept prints `merging T-NNN …` and does what
  a dispatch merge pass does (see **Merge passes**): it merges the base into `task/<ID>` in the
  task's worktree and runs the done checks, the weakening check and the gates there, outside the
  lock; under the lock it lands only if no base moved since, else it makes another pass, up to
  `remerge_rounds`. On a red gate, or when the passes run out, nothing lands: the task goes back to
  `ready` with a Note (`… the next dispatch runs the gates on its merge again (a fix round if red),
  and it returns to review for your accept`), keeping the branch with accept's merge on it. The next
  dispatch starts no fresh attempt: it runs the gates on that branch, a verify fix round if they're
  red (its prompt carries the merge, as above), the usual merge pass if the base moved again, and
  holds the task at `review` again. Any other failed merge makes the task `blocked` with the reason.
  A rejected task's next worker is shown the human's reason and picks up the same branch. Nothing
  opts a task out of a matching rule, and `ergon check` fails a task in `review` whose `task/<ID>`
  branch is gone.
- **5-hour limit.** On a subscription, dispatch reads the plan's 5-hour window just before it
  launches and again after the last worker ends, with one tiny haiku call each (about $0.003).
  Claude Code reports the window only to the whole percent and once per session, and workers share
  it, so no task's share can be read directly. Instead the run records the before and after readings
  and its cost in a `window` history row. Points per dollar, pooled over the last 10 runs whose
  window didn't reset, turn each task's cost into its share: the run summary lists every task's `$`
  and `≈ N% of the 5-hour limit`, and `ergon stats` adds `5h%` columns. Anything else using the plan
  during the run (an interactive session) counts too, so the shares are an upper bound. On an API
  key there's no window and nothing is shown. `limit_probe = false` in `.ergon.toml` turns the
  probes off.
- **Spend cap across runs (`budget_cap`).** `--budget-total` lives in one process, so a dispatch
  restarted after a crash or a reboot starts it from zero. `budget_cap` in `.ergon.toml` covers
  every Claude Code call dispatch makes (workers and their fix rounds, reviews, epic resolvers,
  breakdowns, learn, prep, diagnoses) over a rolling span, and reads spend back from the `cost` of
  the history's `worker_end`, `review`, `breakdown`, `learned`, `prepped`, `diagnosed` and
  `diagnose_failed` rows, so a restarted dispatch sees what was already spent. A row whose `by`
  names a hand-run command (`breakdown`, `learn`) doesn't count; `prepped`, diagnose and resolver
  rows carry no `by`, so a hand-run `ergon prep`, `ergon diagnose` or `ergon finish --resolve`
  counts too. The probes and journal entries write no cost row and aren't counted. A plain number is
  USD over the last 24 hours (`budget_cap = 20`), the only spelling an API key can honour. A % is in
  the plan's units: `"20%"` is 20 points of the 5-hour window over the last 5 hours, `"20%/7d"` 20
  points of the weekly window over the last 7 days; a call's share is its cost times the pooled
  points per dollar of that window (the 5-hour rate above; the weekly one from the `week_*` fields
  of the same `window` rows). A run refuses a % cap when the login reports no such window (an API
  key), when `limit_probe = false`, or before any run has measured a rate, rather than run uncapped.
  No launch, breakdown, learn or prep job, fix round or resolver starts once it would cross the cap:
  with `--budget` (or `budget_call`) set, a launch needs one call's budget left. A run that isn't
  `--watch` then stops launching; a `--watch` run prints `capped   budget_cap …` with when old spend
  leaves the span, and launches again then. Running calls count too: a call's cost reaches the
  history only as it ends, so until then its `--max-budget-usd` is held, taken off what's left for
  every check above. Under `budget_cap` every call gets one, in any run: its job's share of what's
  left after the other calls' holds, that left split evenly among the `--jobs` slots holding
  nothing, and never above `--budget` or `budget_call`. So the calls running at once never add up
  past what the cap had left: with `--jobs 3` and $5 left, three workers launched together get
  about $1.66 each, as does a worker running alone. A hold lasts until its job makes its next
  call or ends; a job ending frees its hold, and dispatch looks again then. `ergon dispatch
  --dry-run` prints the cap's period, its amount in both units, what was spent and what's left; a
  running dispatch's `capped` line also names what its calls hold.
- **Approver signals.** `ergon stats` prints a `red-on-base proof` section once the proof has run
  (runs, red, green on the base, waived, its time, and the count, cost and time of the fix rounds it
  sent back; a branch that changes only test files skips the proof, and that skip counts as waived),
  then a `trust pyramid` section (catches per layer per week from the history: failed
  `verify` rows by their `layer`, old rows with none counting as `runtime`, failed `prove` rows as
  `prove`, review fails as `review`, rejects from review as `human`, guard refusals (`guard` rows,
  written by `ergon hook guard`) as `guard`; answers counted apart; layers it doesn't know are shown
  as they come) with the share caught by `review` + `human`, the number hardening should drive down,
  and `/metrics` charts it as stacked bars. It also prints an `approver signals` section (from the
  event history, falling back to the task file's `approved:` stamp): for the tasks an approver
  approved, how many landed, escalated, blocked (not `outside:` blocks, Ctrl-C or budget stops),
  asked or came back from review, fix rounds per landed task and the tier mix, with a per-week trend
  (`(n<3)` marks thin weeks). By default it shows only your own record (`--approver NAME` for
  another, `--approvers` for all); these are signals, not verdicts.
- **Nested repos (gitlinks).** Every gitlink in the main checkout's index is a companion with no
  config (T-370): its path is its name and its `touches:`, its trunk is the branch its checkout is
  on, and tracker IDs are allowed in its commits (a `[[companion]]` at that path keeps its own
  settings). A task whose `touches:` names a path under it gets a worktree of the nested checkout in
  its own worktree's empty gitlink directory, on `task/<ID>` cut from that trunk. The worker commits
  there, never in the shared checkout (the guard refuses writes to it), then commits the gitlink
  bump in the task worktree citing the ID. The done checks block a branch whose gitlink isn't the
  nested `task/<ID>` tip, saying whether the bump is missing or stale, and one where a commit on the
  nested trunk, not on the branch, cites the task (a worker that committed in the shared checkout).
  Landing merges the nested branch into its trunk first, then the parent branch into its base, so
  the gitlink that lands is on the nested trunk. When the nested trunk moved, the merge pass merges
  it into the nested branch and bumps the gitlink to that merge (a `gitlink_bump` row) before it
  merges the parent's base, whose own bump of the same gitlink then fast-forwards instead of
  conflicting; a conflict round that merges the nested trunk gets the same bump if its worker didn't
  commit one. The worker prompt's "Nested repos … are empty in this worktree" line names only the
  gitlinks the task has no worktree of. `nested_skip = ["vendor/lib"]` (top level in `.ergon.toml`)
  opts gitlinks out, for repos that must never get a worker's commits (someone else's upstream).
- **Skipped:** `human` tasks (listed at the end as yours), and tasks touching a nested repo that
  isn't dispatchable: one `nested_skip` lists, one with no checkout, one whose checkout is on no
  branch (detached), or a directory that holds a gitlink (`touches: [lib]` over `lib/det`). The skip
  line says what makes it dispatchable (take it off `nested_skip`, check it out on its trunk branch,
  name the gitlink's own paths); otherwise work it interactively.
- **Overlap.** A task whose `touches:` share a path with a running one is held, not started, until
  that one lands or blocks, so the second never conflicts with the first. Two entries are shared
  when equal or when one is a parent directory of the other, split on `/` (`ergon` matches
  `ergon/gates.py`, not `ergonx/a.py`); companion names themselves don't count. A task with an empty
  or missing `touches:` overlaps every other task: it waits for all running ones and nothing
  launches beside it (recorded as held with `touches` `["(none declared)"]`). `--dry-run` prints
  `held  T-2 behind T-1` for these (`no touches: declared` for the empty case), and `overlap` for a
  shared path with a task already `doing` elsewhere.
  - **Opt-in `overlap` (T-197).** `.ergon.toml` `overlap` (integer, default 1; `ergon check` refuses
    below 1 or a non-integer) is how many running tasks may share a path. At 1 nothing changes.
    Above 1, a ready task launches beside running tasks it shares paths with while fewer than
    `overlap` of them run, and it relies on the merge gates (**Merge passes**, `remerge_rounds`):
    whichever lands second has the moved base merged in and its gates rerun. Held whatever `overlap`
    is: either task has no `touches:`, a shared path falls under a gate file (`[gates] protect`,
    `.ergon.toml`) or the `repros` directory, or the tasks have different bases (different epics, or
    one in none). The `held` row's `why` says which, the gate-file, reproduction and no-`touches:`
    reasons first, so they hold across bases too. **Different bases stay held on purpose (T-438):**
    two bases only meet when the epic finishes, so a collision would show at its gated merge into
    the trunk (**A clean merge into a moved trunk is gated**, `gates.md`), with cold context and no
    owning worker. The hold stays until those gated epic merges show how often they go red: count
    the `verify` rows with `merged: true`, `task` null and the epic set, by `ok`. `--dry-run` prints `beside  T-2 with T-1: both
    touch <paths> (overlap = N)` for tasks that may run together and keeps `held` for the rest. The
    `dispatched` row gets `beside` (the running task ids it shares paths with) and `beside_touches`
    (the shared paths) when it launches beside any.
  - **By component (opt-in, T-144).** `hold_by = "component"` in `.ergon.toml` (default `"touches"`;
    it needs a `concepts` map) holds two tasks whose `touches:` overlap apart only when they also
    share a component in their `concepts:` tags. Overlapping tasks about different components run
    side by side and don't count toward `overlap`: the launch line says `(beside T-1: touches
    overlap, no shared component)`, the `dispatched` row lists them under `beside` and
    `beside_touches`, and `--dry-run` prints `hold_by    component` and `beside  T-2 with T-1: …,
    but they share no component`. The cases `overlap` always holds (no `touches:`, a gate file or
    `repros` path, different bases) still hold. A shared path can still conflict textually;
    whichever lands second gets the merge passes and conflict rounds (`conflict_rounds`). Only
    current tags count: a task whose `tagged:` stamp is stale (its brief changed, or a tag left the
    map), whose tags were written by hand with no stamp, or whose tags are empty shares every
    component; run `ergon tag` first. A `held` row then also says `components` (the shared ones) or
    `untagged` (whose tags aren't known). The map is read once a run; `check` fails an unknown
    `hold_by` value or `"component"` without a map, and dispatch refuses to start on one, or on a
    map that doesn't hold.
- Dependencies chain within one run: when a task lands, anything that was waiting on it gets picked
  up.

## Epic or task?

**A task is one change or one human action.** It has one tier, one Done when that can be checked,
and a branch that can land by itself: dispatch merges each task branch into its base as soon as
verify and review pass. If a piece of work needs two tiers (a human step and a code step, say), it
is two tasks linked with `depends:`. If one worker can't finish it in one session, or its Done when
lists unrelated outcomes, split it.

**An epic is a goal that takes several tasks that should land together.** Its tasks merge into the
epic branch, and that branch reaches the trunk only when every task is done or dropped. Make an epic
when:
- a half-done state shouldn't reach the trunk (a schema change and the code that reads it, a feature
  that is useless until its last piece lands), or
- the work needs a Goal, Out of scope or Constraints that every task's worker should respect, or
- you want to approve, track and later read about the work as one thing (`ergon approve E-NNN`, the
  merge message, the journal entry).

**A task with no epic** (in `items/`) is a change that makes sense on the trunk by itself: a bug
fix, a doc-drift pass, a config fix. Several such tasks that only share a theme don't need an epic.
Grouping them would hold every fix back until the last one lands.

The quick test: if the work fits one tier and one Done when, and could merge to the trunk alone,
it's a task. If it takes several of those that only make sense together, it's an epic. Its Goal and
scope are the human's call, so an agent may propose one but never opens it: an agent that finds work
too big for one task first asks the person the two questions below, then runs `ergon new epic
"Title" --why "…" --when-done "…"` (it starts `proposed`), fills in Goal / Out of scope /
Constraints, files the tasks it can see under it with `--epic`, and tells the human. Nothing in the
epic runs until a human approves its brief with `ergon approve E-NNN`.

### Before `ergon new epic`: ask why, and what done looks like

Follow the [questions and worked example](SKILL.md#before-ergon-new-epic-ask-why-and-what-done-looks-like) in the main skill.

## Epics → tasks

1. A human or an agent writes the epic (an agent asks the person both questions first, or files them
   empty when dispatched: see above): `ergon new epic "Title" --why "<text>" --when-done "<text>"`
   (it starts `proposed`; each flag's text goes word for word under its heading, in an agent shell,
   or when stdin isn't a terminal, a flag left out leaves its section empty and nothing is prompted
   for or read; in a human's terminal it asks for what the flags leave out, with up to 4 peer
   suggestions or their own words, and follows up on a vague answer until the why names a problem
   someone has today and "when it's done" names something a person could check; a haiku call drafts
   the suggestions, fixed suggestions stand in if the agent call fails, and Enter leaves a section for breakdown to
   ask about; `ergon new task` refuses both flags), then fills in Why (why the person wants it) /
   When it's done (what they expect to be true once it's done) / Goal / Out of scope / Constraints.
   An empty Why or When it's done is fine, and shows as `(empty)`. A human approves the brief with
   `ergon approve E-00N`, which covers all five sections and opens the epic. `ergon reject E-00N
   --reason R` drops an unwanted brief instead. `ergon review` lists proposed epics under EPICS
   AWAITING APPROVAL.
2. Once the brief is approved, `ergon dispatch` breaks the epic down by itself if it has no tasks
   yet (see Dispatch, **Breakdown**), and `ergon breakdown E-00N [--budget USD]` does it on demand.
   Either way, one read-only hard agent (`task-breakdown`) replies with TASK blocks, and each block
   that passes `check`'s rules is filed as a `proposed` task with `source: breakdown E-00N`. With
   the brief's Why or When it's done empty (no heading, or only whitespace), the agent writes no
   TASK blocks: it asks the human instead, one `QUESTION:` line per question, each with an
   `OPTIONS:` line of at most 4 peer suggestions drawn from the brief and the code (the human may
   answer in their own words), and ends `RESULT: asking`. Dispatch files nothing on such an epic
   even on `RESULT: done`; the run is `blocked`, its reason names the empty sections, and the
   `breakdown` history row records `asked` (the empty sections) and `questions` (`[{text,
   options}]`). `ergon breakdown` prints each question with its suggestions, and `ergon serve`'s
   epic page lists them under the run. With both filled it plans tasks that together make every
   "When it's done" item true. An interactive agent asked to "break down E-00N" checks those two
   sections first: if either is empty it asks the human for them (up to 4 peer suggestions each, or
   their own words) instead of creating tasks. In shared mode, filling them changes what the
   approval covers, so the brief is un-approved until a human approves it again with `ergon approve
   E-00N`; then dispatch breaks it down again by itself, once per answered brief (see Dispatch,
   **Breakdown**), or `ergon breakdown E-00N` does it now. `ergon board` marks an open epic with no
   tasks and an empty Why or When it's done `<- breakdown waiting on Why / When it's done`. With
   both filled it does the same as the agent by hand. It reads the epic and the source, creates
   tasks with `ergon new task … --epic E-00N` (a feature with 2 to 4 `--option`s, see the one rule),
   one change or one human action each, fills in What / Done when /
   `tier`/`tier_why`/`depends`/`touches` and **stops**. It doesn't start any of them.
3. The human runs `ergon review`, edits or rejects what's wrong, and runs `ergon approve E-00N` to
   approve the rest at once. On an epic that is still `proposed`, that first approves only the
   brief; running it again approves the tasks.
4. When every task is done or dropped, the epic closes and its branch merges into the trunk (see
   below).

Re-breaking an epic later (`ergon breakdown E-00N` again) only adds new `proposed` tasks. It never
edits existing ones.

## One branch per epic

- **Start.** `ergon start E-00N` cuts `epic/<epic folder name>` from the trunk (`trunk` in
  `.ergon.toml`, default `main`) and checks it out in its own worktree, `<worktrees>/E-00N` (new projects use `.ergon/worktrees`). Your checkout stays on whatever branch it's on. Moving an epic's first task
  to `doing` with `set` does the same, then refuses and tells you to `cd` into that worktree and run
  it again.
- **Work.** Work an epic in the checkout that has its branch. Task files are shared by every
  worktree (they live in the main checkout). Every commit for the epic's tasks goes on that branch,
  including nested-repo gitlink bumps, and cites the task ID. Once the branch exists, `set
  status=doing` on the epic's tasks is refused from any other branch (it names where the branch is
  checked out); other status moves (`ready`, `blocked`, `done`, `dropped`) work from any checkout.
- **Several epics at once.** One worktree per epic, one session (or dispatch run) per worktree.
  `new`, `set`, `start`, `finish` and each dispatch step lock `<state>/items/.lock`. `dispatch
  --dry-run` lists tasks whose `touches:` overlap (epics touching the same files conflict on merge).
- **Finish.** When `set` marks the epic's last open task `done` or `dropped`, it merges the epic
  branch into the trunk with `--no-ff` without switching any checkout. The merge message is `Merge
  E-00N: <title>`, followed by the epic's Goal and each task with the commits that cite it. Then it
  removes the epic's worktree (or detaches it if you're inside it or it holds untracked files),
  deletes the branch, and sets the epic `done`. It **never pushes**.
- **If the merge can't run** (uncommitted changes in the epic's checkout, a conflict, or local
  changes where the trunk is checked out), nothing changes and `set` says why. Fix it (for a
  conflict, merge the trunk into the epic branch), then run `ergon finish E-00N`. `set E-00N
  status=done` is refused, so an epic can't close with its branch unmerged.
- **A conflict with the trunk, resolved by an agent.** `ergon finish E-00N --resolve [--budget USD]
  [--timeout MIN]` hands the conflict to one resolver agent call in the epic's worktree;
  dispatch runs the same resolver when a landing completes a conflicting epic. Details: `gates.md`,
  "An epic's conflict with the trunk".
- **A clean merge into a moved trunk is gated (T-435).** With gates set and the trunk moved, `ergon
  finish` runs the trunk's gates on the merged result first; a red stops the finish. Details:
  `gates.md`, "A clean merge into a moved trunk".
- Nested repos (gitlinks) aren't branched. Their commits land on their own default branch; the epic
  branch only carries the bumps.
- **Dispatch needs only the branch, not the worktree.** It cuts the epic's branch as a ref and never
  checks it out. Once a worktree holds the branch, task landings merge inside it, so uncommitted
  edits there can block a landing: commit or discard them.


## Worker rules and reports

`ergon dispatch` runs `ready`, unblocked tasks without anyone watching. Run it from the main
checkout. `ergon dispatch --dry-run` shows what would run; `--standing`, `--stop` and `--unit …
--write` are human only. Everything else about running it is in `dispatch.md`; verify, review and
landing are in `gates.md`.

What a dispatched worker must know:

- **Per task:** a worktree at `<worktrees>/<ID>` on branch `task/<ID>`, cut from the epic branch or
  the trunk. A headless agent works it there. The project's `worker_rules`
  and policies file are inlined into its prompt; only a human writes the policies file (propose one
  with a `POLICY: <title> — <why>` line before the RESULT line).
- **Its Bash runs sandboxed** (Claude Code's `sandbox` settings, `worker.worker_sandbox()`: seatbelt
  on macOS, bwrap on Linux). Writes reach only its worktree (companion worktrees sit inside it),
  temp (`$TMPDIR`, `/tmp`, the dispatcher's temp dir), tool caches (`~/.cache`, `~/Library/Caches`,
  `~/.npm`, cargo, go and gradle caches), the git dirs a commit writes (never their `hooks/` or
  `config`). With Claude Code, `ergon set` and `ergon new` run outside it. state (`items/`, `runs/`) is out of
  reach, and writes to `~/.zshrc` or `.git/hooks` are refused. Credentials can't be read: `~/.ssh`, `~/.aws`,
  `~/.gnupg`, `~/.netrc`, `~/.git-credentials`, `~/.config/gh` and the registries' publish tokens
  (`~/.npmrc`, `~/.pypirc`, cargo's). The network reaches package registries (PyPI, npm, crates, Go
  proxy) and loopback only; no forge, so no push. It fails closed: no sandbox on the host (no
  bwrap) and the worker's session won't start, and no command retries outside it. It confines Bash
  only: Edit and Write are left to the guard hook. A suite that opens a pty or nests its own
  sandbox can't run those tests in there; the dispatcher's gates run outside it.
  `tests/sandbox_check.py` checks it live.
- **Status is the dispatcher's.** Workers never run `ergon set` (it refuses on a `task/` branch);
  they end with `RESULT: done`, `RESULT: blocked — <why>` or `RESULT: asking`. Work they find but
  don't do goes on `FOUND: <title> — <why>` lines before the RESULT line, each followed by at least
  one `DONE WHEN: …` line and optionally `TOUCHES: a, b`, `TIER: easy|medium|hard|human — <why>`
  and `CATEGORY: feature|bugfix|refactor|chore` lines; a feature adds a `SINGLE:` line, or `CRUX:`
  and `OPTION:` lines (the one rule). Each becomes a task after the run.
- **Questions.** A worker that needs a decision ends with one `QUESTION: <text>` line per question,
  each optionally followed by `OPTIONS: a | b | c` (`<lens>: <approach> — gives up <cost>` entries),
  then `RESULT: asking`. The task parks `blocked` until a human's `ergon answer`; the next dispatch
  resumes the worker's session with the answer.
- **Done** means the worker said so, left no uncommitted changes, a commit on `task/<ID>` cites the
  ID, and verify (`[gates]` static then runtime, or `verify`) and review (where set) passed; then
  the branch merges into its base. A red gate or a review `fail` goes back to the worker in a fix
  round. A worker that finds a failure isn't caused by its branch changes nothing and ends `RESULT:
  blocked — outside: <why>`. Changing a gate file is vetoed unless the task's touches name it.
  Anything else is `blocked`, with the reason in `## Notes`.
- A worker may end with `DECIDED: <what> — <why> — <evidence>` lines for choices the brief left open
  and `EVIDENCE: <path in worktree> — <what it shows>` lines for runtime artifacts (`gates.md`).
- **Overlap.** A task whose `touches:` share a path with a running one is held until that one lands
  or blocks; an empty `touches:` overlaps everything.
- Dispatch also breaks down approved epics with no tasks, runs prep (`fill`, `grade`, `tag`, `quiz`,
  `restate`, `mock`, `arch`, `diagram`) in a free slot, and honours `budget_cap` and the plan's usage limit
  (`dispatch.md`). In an API outage it pauses every launch and probes until the API answers
  (see [Lifecycle](#lifecycle)).


## Lifecycle

```
proposed --(human approve)--> ready --> doing ------> done <--(human accept)--.
    \--(human reject)--> dropped ^ ^     |  \-> blocked -/                    |
                                 | |     |--(dispatch, if marked)--------> review
                                 | \-----|-------------(human reject)--------/
                                 |       |--(worker or reviewer stopped by the usage limit)--> blocked, limited: <reset> <step>
                                 |       |<-(first dispatch scan after the reset; no human)-------------/
                                 |<------|--(a call can't reach the API: outage; branch kept, carried on once a probe answers)
                                 |       \--(worker: RESULT: asking)--> blocked, asking: <session>
                                 \-----(human answer; next dispatch resumes that session)----/
```

Agents move tasks through `ready → doing → done|blocked` with `ergon set T-012 status=doing`. Only
dispatch moves a task into `review`, and only a human's `accept` or `reject` moves it out (`ergon
review`: AWAITING ACCEPTANCE). A dispatched worker that needs a decision ends with `QUESTION:`
lines and `RESULT: asking`. Dispatch parks the task `blocked` with an `asking:` mark (`ergon
review`: AWAITING ANSWER) until a human's `ergon answer` moves it back to `ready` (see Dispatch). A
proposed task with an `## Options` section waits for a human's `ergon choose`, which approves it
once the choice is confirmed (`ergon review`: AWAITING A CHOICE). A worker or reviewer that the
plan's usage limit stops parks its task `blocked` with a `limited:` mark: dispatch resumes it at the reset, a human's `ergon set
T-NNN status=ready` un-parks it sooner. Approval stays. A worker or reviewer whose call can't reach the
API at all (an outage: no network, DNS down) is neither: its task goes back to `ready` with an
`offline:` Notes line, branch and worktree kept, no diagnosis, no human task, no round used. The run
then launches nothing that calls the API (workers, reviews, diagnoses, prep, breakdowns) until a
probe gets an answer, probing with a doubling wait; `dispatch --status` says `paused (API
unreachable)`. Then the task carries on from the step it stopped at. A standing dispatch that slept (a scan gap over 2x `--interval`) prints `slept HH:MM→HH:MM (Nh)`, writes a `slept` history row, and scans at once, so a reset inside the sleep resumes on the first wake and the log says how late. A finished task's commit says what
changed and cites its ID. `## Notes` is context, not instructions, to a worker (vetoes come from
history; docs/shared-state.md); agents only append `- <date> <own name>: …` (not
`dispatch`, `answer by …`). For a `human` task with no code change, record the evidence in the
epic's next commit or in the project's log.

`ergon close ID --as done|dropped --reason R` (human only) closes an approved task whose work landed
elsewhere or that no longer applies.
