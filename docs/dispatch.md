# Dispatch

The workflow guide on this: [`dispatch.md`](../skills/ergon/dispatch.md), [`gates.md`](../skills/ergon/gates.md).

## Codex workers and reviews

List both CLIs in a [`providers`](configuration.md#providers) line in `.ergon/config.toml`. Dispatch resolves the worker at its task tier.
When review is enabled, dispatch resolves the reviewer one tier higher, up to `hard`.
Ergon picks the provider and finds the model for each call.

```toml
providers = ["claude", "codex"]
review = ["easy"]
```

To pin one tier to a provider and a model, add a tier table:

```toml
[tiers.medium]
cli = "codex"
model = "gpt-6.2-sol"
```

A Codex worker, reviewer or text-only helper with no `model` uses the family of its tier.
The [model families and the lookup](configuration.md#model-families-and-the-lookup) name each family and how ergon finds its model.
Text-only helpers run only a [proven zero-tool model](#proven-zero-tool-models) on macOS arm64.
A reviewer needs no zero-tool proof, because it runs in the read-only reader, as breakdown and diagnosis do.

### When dispatch chooses a provider

With two entries in a [`providers`](configuration.md#providers) line, the chooser picks a provider for each tier that names no `cli`.
Dispatch asks it once for each call, and passes the pick on:

- **A fresh worker:** dispatch picks when the task leaves the queue. The pick counts as a running call from then on, so two jobs that start together spread across the providers.
- **An escalated worker:** dispatch picks again for the higher tier.
- **A review:** dispatch picks for the reviewer's own tier when the review starts, so the reviewer can run on another provider than the worker. Both providers review read-only in the worktree, so a binary or big change does not limit the pick.
- **Breakdown, diagnosis, learn, prep and the conflict resolver:** each picks when it launches.

Dispatch keeps a provider when a call carries on earlier work, because a session cannot resume on another provider or model:

- **A round that carries on:** a fix round, an answer, and a restart after a usage limit or an outage. It keeps the provider and the exact model of the task's last worker at that tier. Dispatch reads both from the history, so they survive a dispatch restart. A restart moves to another provider while dispatch holds this one, as the move section below tells.
- **A parked review** keeps the provider and model it was saved with.

A kept round keeps its model when the CLI lists a newer one in the family, with or without a `providers` line. A changed `cli` or `model` setting still wins, and so does a changed `effort`. When the CLI no longer lists the model, the round starts a fresh worker on the newest one.

A held provider stops only the work that no other provider can take. A usage limit, an outage or a missing usage window holds one provider, and the queue skips a task only when every candidate is held. When the chooser skips a listed provider, dispatch prints one line for it in each run, such as `codex skipped: not signed in`.

#### Moving a stopped task to another provider

A usage limit, an outage, a spent `budget_cap` or a stop in mid-call parks its task as before. While dispatch holds the provider that the parked step would carry on with, the next scan chooses again among the other candidates. When one is free, the step restarts there without a wait. This covers a worker, a fix round, a conflict round and a review.

- **A worker or a round** starts a fresh worker on the chosen provider, as a session cannot move between providers. The branch, the worktree, the commits and the round stay. The worker gets the saved task context and what the round was fixing.
- **A review** chooses its reviewer again and does not keep its saved provider. The stopped provider is not a candidate. The worker does not run again.

The `dispatched` row and the `fresh_session` row get `moved_from` and `moved_to`. The `fresh_session` reason names both providers and why the first one is held, such as `the worker provider changed from claude to codex (held by the Claude usage limit)`. Dispatch prints `move` for the restart. A `moved …` Notes line in the task shows the move in `ergon show`.

These rules keep a move safe:

- A held provider is not a candidate until its limit resets or its API answers. So a task cannot loop between two held providers.
- With no free candidate, the task parks as before. It resumes on the first provider that becomes free.
- A move uses up no fix round, no failed attempt and no `--max` launch.
- A tier with `cli` set never moves. Without a `providers` line, nothing moves.

`ergon dispatch --dry-run` names the provider and model it would pick for each task. It also shows the room of each provider. It reads the last recorded reading of each provider, shows its age and makes no model call.
Before the first reading of a provider, and after a recorded window resets, the room line says `no usage reading yet`. A launch reads it. When that leaves the pick open, the task line says `chosen at launch` and names the model of each provider that could run the call.
The `dispatched`, `worker_end` and `review` rows name the CLI and the exact model that ran.

Sign in once with `codex login` in the Codex home your account uses.
Before each launch, dispatch links only `auth.json` into the isolated home.
The link does not copy the sign-in data.
Worker shells cannot read the isolated home or the signed-in home.
Codex CLI 0.178.0 resolves the link before token replacement, so refreshes update the original login.

A custom `CODEX_HOME` must stay outside the project.
The `auth.json` target must also stay outside the project.
`auth.json` must not be hard-linked.
Dispatch refuses the launch when the login is missing or is not a ChatGPT login.
Ergon removes API keys from the launch environment.
[Zero-tool launch evidence](../tests/fixtures/codex/zero-tool-live.md)

### Proven zero-tool models

A text-only helper launches only a model that passed the zero-tool probe.
Each call gets a catalog that holds only the entry for its model.
Ergon checks the exact bytes of that catalog before the launch.
It refuses any other model before a CLI process starts, and the message lists the proven models.

The verdict table in [`zero-tool-models.md`](../tests/fixtures/codex/zero-tool-models.md) lists each proven model, its oldest Codex CLI and its evidence.

To add a model, follow these steps:

1. Build a catalog that holds only the model's entry, as `zero-tool-models.md` describes.
2. Run the probe from `zero-tool-live.md` with that catalog.
3. Pass only if the outgoing request has no `tools` field and no `additional_tools` item.
4. Save the catalog as `tests/fixtures/codex/zero-tool-catalog-<model>.json`.
5. Add a `Pass` row for the model to the verdict table in `zero-tool-models.md`.
6. Add the model to `CATALOGS` in `ergon/codex.py` with the oldest CLI it passed on.
7. Copy the fixture's exact bytes and its SHA-256 into the entry.

The tests compare each entry with its fixture byte for byte.
They also check that `CATALOGS` names exactly the models with a passing verdict.

### Spending caps

Every agent call uses a rolling percentage cap. The default is `budget_cap = "20%"`.
Claude and Codex each get that many points of their 5-hour and 7-day windows over the corresponding rolling spans.
Each provider accounts for its own history, including completed calls from earlier dispatch runs.

Use explicit percentages from 1% to 100% with `--budget`, `--budget-total`, `budget_cap`, `budget_call` or `[standing].budget`.
Each of them also takes `"off"`, for no cap.
If several caps apply, the smallest applies, so `"off"` in one place does not lift a percentage in another. Remove old numeric USD settings or express the new cap as a percentage.
Old window suffixes such as `"20%/7d"` and the `--budget-pct` multiplier need migration to a single percentage.
Ergon refuses numeric dollar settings because their values have no direct mapping to provider points.

With the cap off, spent points never stop a call, and a Codex worker call has no share to stop at.
Ergon still needs verified readings and one point of headroom in the provider's own windows.
Calls to the same provider can overlap. Each call records the change in provider usage between its readings.
Overlapping calls can count the same points more than once. A cap set later counts every recorded change.

Ergon needs fresh verified readings of both windows and at least one point of headroom before a call.
Claude reads its windows with a small haiku probe. Codex reads its account windows without a model turn.
Missing readings, including those from API-key accounts, prevent calls. `limit_probe = false` prevents Claude calls.
See the [Codex evidence](../tests/fixtures/codex/README.md#9-usage-limits-and-recovery).

With a percentage cap, each running call reserves all remaining points of its provider. Calls to the same provider wait for that reservation, including across dispatch processes in one checkout.
Independent providers and local work can run side by side. Calls record observed changes in both windows.
A missing or reset reading after a call charges the window conservatively. A reset time that moves by up to a minute counts as the same window.
One exception: a call that starts an idle window pays what it used. The before-reading has 0 used and a reset within a minute of the read time plus the window's span. The reset then moves later by less than the span minus a minute.
A crash, such as `kill -9` or a power loss, leaves its reservation in history with no end. It holds all points it reserved until its deadline plus the window's span, which is up to 7 days for the 7-day window.
The cap acts between calls for Claude: a running Claude call does not stop at its share, and it can exceed the cap.

Codex worker calls stop in mid-call at their share. The share is the points that the call reserved in each window.
Codex writes the used percentage of both windows to its session file after each model turn. The first reading is the start of the call.
When the points used since then reach the share of a window, dispatch kills the worker. One turn can still go past the share.

The task parks as after a usage limit, with its branch, worktree and session, until the cap has room again.
Its Notes line and the `limited` history row name the points used and the cap. The `worker_end` row holds them in `cap_stop`.
If a turn reports no usable limits, or no reading comes, the call runs on. Dispatch prints one warning that the mid-call stop is off for that call.

Read-only Codex helper calls keep no session file, so they do not stop in mid-call.
Claude's readings themselves need small calls, and other account activity can affect the measured changes.
Old USD history remains available as cost telemetry. Only recorded window points count toward the rolling cap.

### Worker isolation and recovery

The worker policy supports Codex CLI 0.177.4 on macOS arm64. Dispatch checks the effective
sandbox, shell marker, and trusted guard before each call. The guard blocks shell calls and
patches when the guard process fails. The worker sends `FOUND` and `QUESTION` lines to dispatch
because tracker state is read-only. [Isolation evidence](../tests/fixtures/codex/isolation.md)

On Claude, the read-only agents run behind the read-only guard and Claude Code's sandbox. These agents are breakdown, diagnosis, the human-task verifier and the reviewer.
The sandbox refuses writes to the main checkout, every worktree in it, ergon's state, the companion checkouts and the Git directories.
It refuses all network access and reads of the credentials that workers cannot read either.
It exempts no command, so `ergon set` and `ergon new` run inside it too. When the sandbox cannot start, the agent stops at startup.

The sandbox has two limits. Claude Code always gives shell commands a temporary folder they can write to.
The sandbox covers shell commands only, so Read, Grep and Glob depend on the guard and the agent's allow list alone.

After a change to this sandbox, run `python3 tests/sandbox_check.py --read-only`. It runs a real `claude -p` session and needs a host where the sandbox can start.

Dispatch checks the saved Codex thread, model setting, and launch policy before resume.
When the provider changes or the session no longer matches, dispatch starts a fresh worker with
the saved task context. The history records the reason. Claude resumes still use Claude's
transcript age and context limits.

`ergon show T-NNN` and the task page show the recorded turn of each Codex worker run.
The block gives the turn time, tool calls, files changed by recorded patches and failed commands.
It shows turn tokens, peak input as a share of the context window, and the highest recorded usage limit share.
It includes the last five commands, the full final message and any reasoning summaries in the session file.
If the file holds no summary text, the block says "no reasoning text recorded".
If the session file is missing or unreadable, the block says so.

Dispatch retries Codex connection failures with bounded backoff. A usage-limit response parks
the affected call until the reported reset or a fallback retry time. Calls on healthy providers
can continue. A parked review keeps its assigned provider and model.

### Codex worker effort

```toml
[tiers.easy]
cli = "codex"
model = "gpt-6.2-sol"
effort = "low"
```

The task's `effort:` wins over the active tier's `effort`. If neither is set, dispatch leaves the level to Codex.
An explicit level needs a model whose levels the Codex lookup lists. Unfamiliar models can use the provider default.
Codex checks the effective configuration before launch and the recorded turn after launch.
Model access depends on your account. `codex debug models --bundled` lists the models and their levels.

Both CLIs reuse the effort on compatible fixes and resumes.
Dispatch starts a fresh session and records a reason if the effort changes or the previous effort cannot be verified.
An escalation uses the new tier's effort unless the task provides a level.
Review and helper calls own their settings.
See the [Claude Code worker effort example](configuration.md#claude-code-worker-effort) for Claude Code levels.

### Read-only reviews

Both reviewers run read-only in the task's worktree, with the same prompt and the same agent file.
The prompt holds the brief, each diff and the path of each evidence file. A diff over 100,000 characters comes as its `--stat`.
A binary change, a long diff or a binary evidence file does not stop the review.

- **Claude Code** runs the reviewer with `dontAsk`, the read-only command list, the read-only guard and the read-only sandbox.
- **Codex** runs it in the read-only reader, as breakdown and diagnosis run. Its profile grants no write and no network.

Both reviewers can read the task's companion worktrees and run `git -C <companion worktree> diff`.
The Codex profile also reads each companion's Git directory, even when the companion repo is outside the project.

Neither reviewer runs tests, because the gates already ran them. The reviewer reads the code and the evidence.
On both providers, a fail with a `REPRO` goes through the same rerun before a fix round.
`REVIEW: incomplete` and a reply with no verdict line go to a human.

## Running tasks

- `ergon dispatch` runs approved tasks headless, in parallel: one worktree, one `task/<ID>` branch and one headless worker per task. Finished branches merge into their epic. A run also picks up tasks you approve while workers run (rescanning every `--interval` seconds) and runs them in parallel when they share no `touches:` path with a running task; an overlapping one waits for its blocker, unless `overlap` in `.ergon/config.toml` (default 1) is above 1: then up to that many running tasks may share a path and run side by side, relying on the merge gates (a base that moved gets merged in and its gates rerun before landing). Tasks with no `touches:`, a shared gate file or reproduction, or different bases are held whatever `overlap` is. Tasks on different bases (two epics, or an epic and the trunk) stay held on purpose: what they break together only shows when the epic finishes, at its gated merge into the trunk, with no worker on it. The hold stays until those gated epic merges (`verify` rows with `merged: true`, `task` null and the epic set) show how often they go red: `ergon report` prints that count as `Gated epic merges: N ran, M red` (a merge and its fix rounds count once), the data the T-438 decision waits on. No code is ever pushed; the only thing ergon pushes is the task state branch, and only in opt-in [shared mode](teams.md). `ergon dispatch --watch [--interval SEC]` keeps running and waits when the rolling provider cap is spent. See Spending caps above. A running dispatch keeps `<state>/runs/dispatch/status.json` (local, like the rest of `runs/`): its `pid`, `started`, `mode` (`plain` or `watch`), `interval`, `last_scan` and `beat` (epoch seconds), its `state` and this run's `spend` by kind (`workers`, `reviews`, `breakdowns`, `learn`, `prep`, `diagnose`) with their sum `spent` and `cap_left`, the remaining percentage points. `state` is `running`; `paused` with `why` (`usage limit`, `API unreachable`, `cap`, or `sync failed: …`) and `until` (the reset, the next outage probe, when old spend leaves the cap's span, or the next scan; `null` when unknown); or `stopped` with `why` (`Ctrl-C`, `cap`, `API unreachable`, `usage limit`, `--max reached`, `drained`, or `crashed: …`), written on exit. It is rewritten atomically each scan and at least every `--interval`, and holds only the latest state. A crash or `kill -9` writes nothing, so a reader (`dispatch_status()` in `ergon/dispatch.py`) takes a file whose pid is gone, or whose `beat` is more than 5 intervals old, as `stopped`. With `review` set, a reviewer one tier up must pass each branch before it lands; on a fail, dispatch hands the findings back to the worker (resuming its session while the prompt cache is warm, else a fresh one) and reviews again, up to `review_rounds` times (default 2), before it blocks the task with every round's reason in Notes. A branch that conflicts with its base, because the base moved meanwhile, goes back to its worker the same way to merge the base in, up to `conflict_rounds` times (default 1), before it blocks for a hand merge. A branch whose base moved but merges cleanly is never landed untested: dispatch merges the base into it itself and runs the gates again on the merge (a red there goes back to the worker as a verify fix round), up to `remerge_rounds` passes (default 3) if the base keeps moving. A run's finished tasks that land on a common branch take those passes in line, one at a time, those that made more passes first; waiting for another uses up no pass. The line covers one run only. `touches_limit` in `.ergon/config.toml` (default 10) sets how many `touches:` entries an open task may list before `ergon check` and `ergon review` warn: a task that long may be more than one worker finishes in one session, so split it or make it an epic. The warning never blocks approval or dispatch, or fails `check`. A worker that needs a decision ends with `QUESTION:` lines (and optional `OPTIONS:`) and `RESULT: asking`; the options are peers written `<lens>: <approach> — gives up <cost>` and shown in lens order by `ergon answer`, `ergon review`, `/review` and `/t/T-NNN`, none recommended (`ergon answer` takes a lens name; an old `[options: …]` note answers by number). Dispatch keeps its branch and worktree and parks the task `blocked` under AWAITING ANSWER. You reply with `ergon answer <ID>` (human only, like `approve`), and the next dispatch scan resumes that worker with your answer: a `--watch` run (or a run still going) picks it up without a restart, and so does a task it ran that you move back to ready (`ergon set`, a re-approve). A task nobody touches after it blocks is not rerun by the same run. A bugfix, refactor or chore follow-up a worker files is approved by inheritance and worked in the same run (not counted in `--max`, and subject to the rolling cap; `follow_ups`, default 10, bounds them per run); the board, `/t/T-NNN`, `ergon show` and `ergon report` show a done task as `done, N follow-ups open` until they close.
- If the worker ends `RESULT: blocked`, dispatch gives it one quit round before any escalation. Edits or commits that the run left, companions included, do not change that. A block with a `re-plan:` or `outside:` reason or a `report_only` task is exempt. A task has one quit round per dispatch, for workers on its original tier, including fix and conflict rounds.

  Dispatch resumes the session when possible, else starts a fresh worker with the block reason. The round keeps the work already on the branch, and must finish the task or name the exact obstacle. Its result stands, subject to the usual gates and escalation. Caps, the usage limit and a human's close can stop the round. The quit round is independent of `--until-done`.
- A dispatched worker ends with one `DECIDED: <what> — <why> — <evidence>` line per choice it made that the brief left open, the evidence a pointer (`file:line`, a commit, a command's result). Dispatch records each run's lines as one `decided` history row and lists them in the reviewer's prompt. The reviewer fails a branch whose DECIDED line settles behaviour a user would notice that the brief left open: that should have been a `QUESTION:`. `/t/T-NNN` lists them per run.
- **Companion repos**: a separate repo checked out inside this one (say, a public product repo inside a private install). Each task that touches it gets its own worktree of that repo too. You can also refuse commits there that cite tracker IDs.

## Epic branches and finishing

- Each epic gets its own branch, worked in its own git worktree. When its last task closes, the branch merges back with a message listing every task and the commits that cite it. If the trunk moved and the branch conflicts with it, `ergon finish E-NNN --resolve` has a resolver agent merge the trunk into the epic's worktree under a conflict round's contract; its merge is checked (a merge commit citing the epic, no conflict markers, a clean merge, no gate file or suppression marker the merge itself adds) and the trunk's gates run there before anything merges, and a miss puts the branch back and merges nothing. Dispatch does the same once when an epic's last task lands into a conflicting trunk, with `conflict_rounds` above 0. A clean merge into a trunk that moved since the epic branched is never landed ungated either: with gates set, `finish` (and dispatch's auto-finish) merges the trunk into the epic's branch in its worktree and runs the gates there first, and a pass is a `verify` row marked `merged`; a red stops the finish with the gate output and the branch is put back, or, with `--resolve` or in dispatch (`conflict_rounds` above 0), goes to a fix worker for up to `conflict_rounds` rounds first. A trunk that hasn't moved lands with no extra gate run. A dispatch also finishes an epic left complete but unmerged — its last task closed outside the run, or an earlier finish failed — ahead of launching more work: a clean merge lands inline, a conflicted or stale-gated one takes the next free slot; a finish that couldn't land is retried once the epic's branch, the trunk or the worktree's dirty files change.

## Keeping it running

- **Keep-awake and low battery.** While a dispatch loop has running slots, it holds the device awake: `caffeinate -i -s` on macOS, `systemd-inhibit --what=sleep:idle` on Linux (caffeinate first, whichever is on PATH; a platform with neither runs without a hold). The hold ends with the loop, and a dispatch with nothing running holds nothing. On macOS `-s` only prevents system sleep on AC power, so closing the lid on battery still sleeps the Mac: the hold can't stop that. And while the hold is up a closed lid sleeps the display (`pmset displaysleepnow` whenever ioreg's `AppleClamshellState` reads closed, every couple of seconds) — the hold would otherwise keep the panel lit behind the lid; nothing dims while an external display is attached, since that's clamshell mode: a screen someone's watching. On battery discharging below 20%, dispatch launches nothing more: running workers finish, `status.json` says `paused` with `why: battery`, and launches resume once the battery charges or reaches 20%. A `paused: battery` run that ends says `paused by low battery` and names the 20% threshold.
- **An API outage.** A `claude` call that can't reach the API at all (no network, DNS down: Claude Code ends it with `API Error: Can't reach the API server …`, `api_error: connection_failed` and no HTTP status) is neither the task's fault nor the usage limit, which stays only the plan's limit message. A task whose worker, fix round, conflict round or reviewer hit one goes back to `ready` with an `offline: …` Notes line and an `offline` history row. It keeps its branch and worktree, and isn't `blocked`, so it gets no diagnosis (its once-per-approval retry stays unused) and no human task, and it uses up no round. From that first failure the run launches nothing that calls the API (tasks, fix, conflict and until-done rounds, reviews, breakdowns, learn, diagnoses, prep, epic finishes): a step about to start parks the same way, and a diagnosis, prep or learn job the outage stopped is sent again later rather than counted as failed. It prints `outage …`, `status.json` says `paused`, `why: API unreachable`, `until` the next probe, and it probes the API with one tiny haiku call (even with `limit_probe = false`): one `--interval` (at least 1s) after the failure, then twice as long each time, up to 30 minutes. The wait starts over only once a task's call reaches the API again, so a task whose calls keep failing while probes get through is retried less and less often. When a probe gets an answer, launches resume and the parked task carries on from the step it stopped at: its worker's session resumed while the prompt cache is warm, else a fresh worker on the same branch told to carry on. A plain run doesn't wait for the network: once nothing runs it ends `stopped`, `why: API unreachable`, and while a task waits from an outage the next `ergon dispatch` probes before it launches anything. `--dry-run` lists such a task as `carries on its run (an API outage stopped it; a probe first)`.
- `ergon dispatch --standing` (human only: refused in an agent shell) is `--watch` detached from the terminal: it starts in a session of its own (setsid), so it outlives the shell that started it, writes its output to `<state>/runs/dispatch-<time>.log`, and returns at once with its pid and log. It uses the rolling provider cap across restarts. It takes `jobs`, `interval` and the optional percentage `budget` from `[standing]` (defaults 3, 30, and the configured cap). One per checkout: an flock on `<state>/runs/dispatch/standing.lock`, held for the whole run, refuses a second start and names the running one's pid and log. The detached process supervises the loop: a loop that dies by a signal or an uncaught exception is restarted after `backoff` seconds (default 10, doubling each time, at most an hour), up to `restarts` (default 5) crashes in a row; a loop that ran 10 minutes before crashing starts the count afresh. Each restart is written to `status.json` (`paused`, `why: restarting after a crash (N/M): …`, and `restarts`), and past the limit it says `stopped` with the last crash. A loop that ends without crashing (a refusal, `--max`) isn't restarted. `ergon dispatch --stop` (human only) sends it SIGINT: it launches nothing more, lets running workers finish and exits, and `status.json` says `stopped`, `why: --stop`; a second `--stop` kills the workers and marks them blocked, as a second Ctrl-C does. `ergon dispatch --status` prints `status.json` as `dispatch_status()` reads it, and the standing dispatch's pid and log. Its `status.json` has `mode: standing`, `supervisor` (the pid `--stop` signals) and `restarts`.
- **A dispatch that dies mid-task.** A dispatch that crashes, is killed (`kill -9`) or loses the machine while a task runs leaves that task at `doing`, with its `task/<ID>` branch, worktree and commits. The next dispatch run in the same clone (a standing loop's restart included) checks at its first scan, after shared mode's sync: a `doing` task this clone launched (its newest `dispatched`, `status` or `approved` history row is the launch), whose dispatch process (the `pid` on that row) is gone, goes back to `ready` with a `dispatch: stranded:` Notes line naming its branch and worktree, a `stranded` history row and a `stranded T-NNN` line. It is then launched again like any task: the branch and worktree are reused, so the dead run's commits stay, and it lands only through the worker, gates, review and human accept any launch needs. Recovery itself merges and deletes nothing. A task whose dispatch is still alive (another dispatch in this checkout) is left alone; in shared mode so is one whose newest claim on the state branch isn't this clone's dispatch, and another clone never touches it (the work is only in the clone that ran it). Nothing to do in most cases; the one exception is a task launched before this check existed (its `dispatched` row has no `pid`): dispatch says `left at doing`, and if no dispatch is running it, `ergon set T-NNN status=ready` lets the next run launch it on its kept branch. A worker process the dead dispatch started may outlive it; recovery doesn't look for one. In shared mode the recovered task is also held for the clone it died in: its `dispatch: stranded:` Note ends `(held: <clone>)`, so only that clone's dispatch restarts it (a claim there releases the hold). To release it to any clone, a human deletes that `(held: …)` from the end of the Note by hand and syncs; the clone then starts it afresh.
- **Start it at login.** `ergon dispatch --unit launchd` (macOS) or `--unit systemd` (Linux) prints a user unit that runs this checkout's `ergon dispatch --standing --foreground`: the standing dispatch in the service manager's own process, with the same lock, log, `status.json` and `--stop`, so `--status`, `--stop` and the board work as usual. The unit names the absolute path of the `ergon` you ran, this checkout as its working directory, your shell's `PATH` (a login service has none of `~/.local/bin` or brew, so it would find neither the configured CLI nor `git`), a restart after a failure but not after a `--stop` (which exits 0), a 10-minute stop timeout so running workers finish, and `<state>/runs/dispatch/service.log` for what is printed before the dispatch log opens. Its name carries a hash of the checkout's path, so two checkouts get two units. ergon never loads or starts it. `--write` (human only) saves it in the service folder instead of printing it, says whether it wrote, replaced or left it unchanged, and still loads nothing; rerun it after moving the checkout or reinstalling ergon, then unload and load the unit again. Install it by hand:

  ```sh
  # macOS (launchd)
  ergon dispatch --unit launchd --write          # or: ergon dispatch --unit launchd > <the path it prints on stderr>
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.ergon.dispatch.<name>.plist   # starts it now and at each login
  launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/dev.ergon.dispatch.<name>.plist     # stops it (as --stop does) and unloads it

  # Linux (systemd user unit)
  ergon dispatch --unit systemd --write          # or save stdout as ~/.config/systemd/user/ergon-dispatch-<name>.service
  systemctl --user daemon-reload
  systemctl --user enable --now ergon-dispatch-<name>.service    # starts it now and at each login
  systemctl --user disable --now ergon-dispatch-<name>.service   # stops it (as --stop does) and drops it from login
  loginctl enable-linger "$USER"                                  # optional: start it at boot, before you log in
  ```

  Once it is loaded, a bare `ergon dispatch` in any checkout of the project starts the standing
  dispatch in the service manager rather than running in your terminal (a run with shaping flags
  — `--ids`, `--max`, `--watch` and the rest — is a custom run and still goes in the foreground).
  `ergon dispatch --stop` stops it too; the service manager leaves it stopped, and the next
  `ergon dispatch` run starts it again (a `launchctl kickstart` / `systemctl --user start` —
  never a load, so a unit that was written but never loaded, or unloaded by hand, stays off).
  `--dry-run` and runs in an agent shell do neither.
- `ergon board` and `ergon review` start with dispatch's state, as `dispatch_status()` reads `status.json`: `dispatch  running since HH:MM (watch)` (the mode: `plain`, `watch` or `standing`), `dispatch  paused until HH:MM: usage limit` (or `API unreachable`, `cap`, `sync failed: …`, a restart after a crash), `dispatch  stopped: cap reached` (or the stop's why, such as `drained`, `Ctrl-C` or `its process (N) is gone`), or `dispatch: not running` with no status file. A second line shows the rolling percentage cap and remaining points of both windows for each provider. The board also shows the share of the limits by kind, as `5h 11%, 7d 2%`, over the last 5 hours. With no calls in them it shows this run's share. When dispatch stops, the board names `ergon dispatch --standing` as the command to start it. `ergon serve`'s board shows the same in a Dispatch section, with a table of the share by kind (`workers`, `reviews`, then the automatic steps) over the same period, and redraws it every few seconds from `/live.json`, whose `dispatch` field holds the same view.

## Diagnosing a blocked task

- `ergon diagnose T-NNN [--budget PCT] [--timeout MIN]` asks a read-only agent why a blocked task blocked. It runs in the task's kept worktree, so it sees the branch as the worker left it, uncommitted files included (the main checkout, reading the branch through git, if the worktree is gone). It reads the block's reason, the task's brief and Notes, the newest `blocked` history row, the tail of that run's log, and the branch's `git log` and `git diff` against its base. It replies `DIAGNOSIS: <cause>` and one `NEXT: fix` (with one TASK block, checked as a breakdown's block is), `NEXT: retry — <cause that has passed>`, `NEXT: replan — <note>` (with one human TASK block) or `NEXT: close — done | dropped — <evidence>`. ergon writes a `diagnosis:` line to the task's Notes and a `diagnosed` history row naming the block it read. A reply with no NEXT line, a refused fix block, or a close with no evidence or with neither word is written as `next: none` with a warning. Then it takes the next step, and leaves a `diagnosis next:` Notes line and a `diagnosis_next` history row for it:
  - **fix**: the TASK block is filed as a task with `source:` the blocked task, and the blocked task depends on it. It is `proposed`, or `ready` by inheritance under the same rules as a worker's FOUND line (a bugfix, refactor or chore, not human tier, touches declared and none protected, within `follow_up_depth`, approvals not signed, a Done when). A feature, or a fix that touches nothing, waits at `proposed` for a human. A block whose `depends:` leads back to the blocked task isn't filed.
  - **retry**: the task goes from `blocked` back to `ready`, but only if its approval still holds (an inherited one included), verifies where approvals are signed, and its brief is the one that was approved (the digest the `approved` row recorded). When the block was a red gate, ergon first reruns that gate on a clean worktree of the base, and retries only if it is green. Otherwise the retry is refused and the task waits for a human. With `diagnose = false`, a worker's `RESULT: blocked` also filed a proposed human task for its question, and the retry leaves the task depending on it: a diagnosis doesn't close a question handed to a human. The Notes line says the task waits on that task, and `ergon review` lists it under RETRIED, WAITING ON ITS QUESTION with `act: ergon reject <its question> --reason R`. That drops the question and takes it out of the task's `depends:`, so the retry runs at the next dispatch. Approving the question, doing it and closing it works too.
  - **replan**: one checked human TASK block is filed as a proposed task, and the blocked task depends on it. Its Commands section gives shell commands. Dispatch never runs them. A human runs them with `ergon approve` on that task alone, which then verifies the work (see [Commands](commands.md)). A missing or refused block files a fallback task instead.
  - **close**: the diagnosis suggests closing the task, as `done` or as `dropped`, when that is the whole answer. It files no task and adds no dependency, and the task stays `blocked`. You decide: close it, or run it again. Until then `ergon set T-NNN status=ready` and `status=doing` are refused in an agent shell. With `diagnose = false`, a worker's `RESULT: blocked` also filed a proposed human task. The suggestion then names that task and the `ergon reject` command that drops it.
  - **Once only**: a task that blocks again for the same reason after a retry gets no fix, retry or replan, whatever NEXT says. Its Notes say it waits for a human. A close is still suggested, because it moves nothing.

  No step changes a task's tier, `touches:` or `accept:`. It refuses a task that isn't blocked, one parked by the usage limit or on a question, and a block already diagnosed. It writes nothing if any checkout or the worktree changed while it ran (its `git status`, HEAD, or a changed file's content).

  Dispatch runs it for you: with `diagnose = true` (the default), each scan diagnoses every blocked task whose newest block has no `diagnosed` row yet, the block a task of this run just hit or one from an earlier run, each in a `--jobs` slot (`diagnose T-NNN` in the output). It skips a usage-limit park, a question, and a block a second Ctrl-C left. A block is diagnosed once, across restarts too; a run that fails is tried again by the next dispatch, not the next scan. Its provider window consumption counts toward the rolling cap. A spent cap, a usage-limit pause or an API outage holds it until a scan that can run it (a diagnosis that couldn't reach the API isn't a failed one: the run sends it again once a probe answers). A retry it makes relaunches the task in the same run. With it on, a worker's `RESULT: blocked` files no human task (`pending  T-NNN` in the output): the diagnosis's replan files that, informed by the cause, and a fix or retry leaves nothing to clear. A red gate on the base still files its gate fix. `--dry-run` lists each as `would run  diagnose T-NNN`. `diagnose = false` turns it off, and a worker's `RESULT: blocked` files its human task as before.

  Before each dispatch scan selects tasks, it releases blocked tasks whose dependencies are all done. At least one dependency must have become done after the newest block. The task's approval and brief must pass the retry checks. A usage-limit park, a question, an open close suggestion or a block with a `base_red` row prevents release. A dropped dependency also prevents release.

  `ergon set`, `ergon close --as done` and `ergon accept` also check for releases after they finish a task. `ergon approve` checks after it approves a blocked task again. These commands print each release and its dependencies.

  A release writes a `status` row and one Notes line naming the dependencies. The task can launch in the same run. Release leaves the retry count as it was. A refused release leaves the task blocked and writes nothing.

  When all dependencies are done, `ergon review` shows a release refusal in the blocked task's `next:` line. The board and task page show it too. For an approval or brief refusal, `act:` suggests approval if `ergon approve` accepts the task. Otherwise, `act:` keeps its usual command.

  In shared mode, local history must identify the current block on the state branch. A dependency's completion in another clone can count when its state commit descends from the block's commit. Older shared blocks with no recorded state parent need a human to release them.

  `ergon review` lists every blocked task that isn't asking or `limited` under BLOCKED, with its newest block's diagnosis, the step filed for it, and the command that acts on it (`act:`). The step is `fix T-NNN (proposed)` (act: `ergon approve T-NNN`), `fix T-NNN (ready)` (act: `ergon dispatch`), `retried at HH:MM`, `re-plan T-NNN (proposed)`, `close suggested as done: <evidence>` (act: the full `ergon close` command, with the evidence quoted for the shell), or `waits for you (<why>)` after a repeated block, a refused retry or no NEXT (act: `ergon show`, then `ergon set <ID> status=ready` or `ergon close`). A block with no diagnosis yet says `diagnosis pending` (`diagnose = false` when that's set in `.ergon/config.toml`, `diagnosis failed: <why>` after a failed run), keeps the run's log path, and its act is `ergon diagnose <ID>`. The board's BLOCKED group and `/t/T-NNN` show the same lines, escaped, with the filed task linked. The full text stays in the task's Notes (`ergon show`).

  `ergon review -i` also walks the tasks with a close suggestion. It offers close as done, close as dropped, retry, skip and quit. The evidence is the default reason. A close is the same as `ergon close`: one confirmation, and one signature where decisions are signed. A retry moves the task to `ready`.
