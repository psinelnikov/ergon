# ergon

A task tracker for repos where AI agents do much of the work. **Humans approve, agents execute.**

- One markdown file per task and per epic. Frontmatter is the state; the body is the brief. The files are local and gitignored by default (a team can [share them](#shared-task-state-for-teams)), and the commits that cite task IDs are the permanent record.
- Every task is sized by the cheapest model tier that can do it: `haiku`, `sonnet`, `opus` or `human`.
- Agents can propose tasks, but only a human can approve one. This is enforced by the CLI, by a lint, by a Claude Code hook and, if you opt in, by a git hook that covers every other agent too (see [Agents other than Claude Code](#agents-other-than-claude-code)). It's a speed bump, not a security boundary, unless you turn on [signed approvals](#signed-approvals-in-local-mode).
- One exception: a follow-up that a dispatched worker reports on a `FOUND:` line, and that isn't a feature, is approved by inheritance from the task that found it and filed `ready`. All five conditions must hold when it is filed: its category is `bugfix`, `refactor` or `chore` (empty counts as feature); its tier isn't `human`; it declares `touches:` and none of them falls under a `[[protect]]` rule; it is at most `follow_up_depth` follow-ups (default 3, `0` turns this off) from a human-approved task; and approvals aren't signed (in shared mode, or with `[signing]`, follow-ups stay `proposed`: a parent's signature can't vouch for a task that didn't exist when it was signed). The run that found it must also have finished, past its reviewer if one is set. Its stamp names it: `approved: auto bugfix follow-up of T-095 (root T-095, Pavel Sinelnikov 2026-11-17)`. `ergon check` fails one whose stamp no longer holds, and the guard refuses an agent's change to its `category:` or `touches:`. Features always wait for you.
- You choose how a feature is built before you approve it. An agent that proposes a feature files a crux and 2 to 4 lens options as the task's `## Options` section (`ergon new task "Title" --tier sonnet --crux "<what the choice turns on>" --option "<lens>: <approach> | <optimizes for> | <gives up> | <regret if>" --option "..."`; in an agent shell a feature with no crux or with malformed options (recommendation wording, a repeated or unknown lens, a missing field, a too-short option, fewer than 2 or more than 4) is refused with each problem named, and a valid one is written in lens order; a bugfix, refactor or chore needs none; for you, plain `--option "<approach>"` text writes an unmarked numbered list). A breakdown's TASK blocks follow the same rule, in lens format: each has a `category:` (empty reads as feature) and a `## Options` section of a `Crux:` line and 2 to 4 lens options (`- <lens>: <approach>` with `Optimizes for:`, `Gives up:` and `Regret if:` lines, in the order minimal, durable, operator, risk, defer, at most one per lens). A block is refused, with the reason in the warning and never repaired, for recommendation wording, a repeated or unknown lens, a missing field, an option under half the median length, no Crux, an old numbered list, or an unknown category; a feature block with no options is refused too, a bugfix, refactor or chore may have none. Filing writes the section in lens order. `ergon review` lists such tasks under AWAITING A CHOICE with their options, and `ergon show` prints them. You pick lens options by name: `ergon choose T-NNN <lens>` for one, or several to combine them (`ergon choose T-NNN operator minimal` writes `Chosen: minimal + operator by <name> <date>`, the lenses in lens order; the worker builds what the named options share and takes each one's distinct part). A numbered list is picked with exactly one number, `ergon choose T-NNN <N>` (`Chosen: <N> by <name> <date>`), and `ergon choose T-NNN --own "<text>"` gives your own approach on either. `ergon choose` refuses an unknown or repeated lens, a lens on a numbered list and a number on lens options; with nothing given it offers the options and takes lens names, a number or your own words, as `c` in `review -i` does. Like `approve`, it is human only: it refuses in an agent shell, asks you to confirm, and works on a `proposed` task only. It writes the `Chosen:` line as the section's first line and a `chosen` history row (`option`, `text`, and for a lens choice `options`, the list of lenses) — and a confirmed choice approves the task, as `ergon approve` would have it. In `review -i` it works the other way: `c` writes the choice and `a` approves, so the tier and the brief can still be edited in between. `ergon approve` refuses a task with options and no choice, and `ergon check` fails one past `proposed`; a task without options is approved as before. The guard refuses an agent's edit of the `Chosen:` line and `ergon choose` run from a tool call. A choice never changes the tier, `touches:` or `accept:`: if the option you want needs a different tier, say no and edit it first — confirming the choice approves. `ergon learn` files each harden task with the class's crux and 2 to 4 lens options as its `## Options` (in lens order, none recommended; a class whose options are missing, recommend a choice, or repeat a lens gets no `## Options` and a Notes line saying why); a class that joins an open harden task leaves that task's options alone and only lists its own lens entries in the Notes.
- `## Options` can also be written in the lens format, which presents the options as peers with none recommended: one `Crux:` line saying what the choice turns on, then one option per lens (`minimal`, `durable`, `operator`, `risk`, `defer`), each a `- <lens>: <approach>` bullet with indented `Optimizes for:`, `Gives up:` and `Regret if:` lines under it. A section with a `Crux:` line or a `- <word>: …` bullet reads as lens format, and its options come back in lens order whatever order they were written in (an old `Chosen: <N>` counts in that order; `Chosen: <lens>[ + <lens> ...]` names them); a numbered section reads and is checked as before. `ergon check` fails a lens-format section with recommendation wording (`recommend`, `recommended`, `preferred`, `best`, as whole words in any case, in the crux or any option), an unknown or repeated lens, a missing or empty approach or field, an option under half the median option's length, a missing or empty `Crux:`, or fewer than 2 or more than 4 options, and a `Chosen:` line naming a lens the section lacks, or one twice. `ergon show`, `ergon review`, `review -i`, `/review` and `/t/T-NNN` print the crux and each option's fields in lens order with none marked recommended and every chosen lens marked; `ergon show` and `review -i` print the task file with its `## Options` section replaced by that rendering, so an old `(recommended)` or the written order never shows.
- A task is one change or one human action that can land on its own. An epic is a goal that takes several tasks that should land together (see [Epic or task?](skills/ergon/SKILL.md#epic-or-task)).
- Each epic gets its own branch, worked in its own git worktree. When its last task closes, the branch merges back with a message listing every task and the commits that cite it. If the trunk moved and the branch conflicts with it, `ergon finish E-NNN --resolve` has an agent (`claude -p`, task-opus) merge the trunk into the epic's worktree under a conflict round's contract; its merge is checked (a merge commit citing the epic, no conflict markers, a clean merge, no gate file or suppression marker the merge itself adds) and the trunk's gates run there before anything merges, and a miss puts the branch back and merges nothing. Dispatch does the same once when an epic's last task lands into a conflicting trunk, with `conflict_rounds` above 0.
- `ergon dispatch` runs approved tasks headless, in parallel: one worktree, one `task/<ID>` branch and one `claude -p` worker per task. Finished branches merge into their epic. A run also picks up tasks you approve while workers run (rescanning every `--interval` seconds) and runs them in parallel when they share no `touches:` path with a running task; an overlapping one waits for its blocker, unless `overlap` in `.ergon.toml` (default 1) is above 1: then up to that many running tasks may share a path and run side by side, relying on the merge gates (a base that moved gets merged in and its gates rerun before landing). Tasks with no `touches:`, a shared gate file or reproduction, or different bases are held whatever `overlap` is. No code is ever pushed; the only thing ergon pushes is the task state branch, and only in opt-in [shared mode](#shared-task-state-for-teams). `ergon dispatch --watch --budget-total USD [--interval SEC]` keeps running and picks up tasks you approve meanwhile, until the cap is reached or Ctrl-C (running workers finish; a second Ctrl-C kills them and marks them blocked). `--budget-total` lives in one process, so a dispatch restarted after a crash or a reboot starts it from zero; `budget_cap` in `.ergon.toml` doesn't: it caps what dispatch's `claude -p` calls (workers, reviews, resolvers, breakdowns, learn, prep, diagnoses) spend over a rolling span, read back from the cost fields of the history, so a restart sees what was already spent. `budget_cap = 20` is USD over the last 24 hours; `"20%"` is 20 points of the plan's 5-hour window over the last 5 hours, and `"20%/7d"` 20 points of the weekly window over the last 7 days (a call's share is its cost times the measured points per dollar, the rate the run summary shows). A % cap needs a subscription: on an API key there is no window, and dispatch refuses it rather than run uncapped. No launch or job starts once it would cross the cap (with `--budget`, once less than one call's budget is left); a `--watch` run then waits, and says when old spend leaves the span, and `--watch` runs on `budget_cap` alone, without `--budget-total`. Under `--watch` every call passes `--max-budget-usd`: `--budget`, else `budget_call` from `.ergon.toml`, never more than what's left of the cap. `ergon dispatch --dry-run` prints the cap's period, its amount in both units, what was spent and what's left. A running dispatch keeps `<state>/runs/dispatch/status.json` (local, like the rest of `runs/`): its `pid`, `started`, `mode` (`plain` or `watch`), `interval`, `last_scan` and `beat` (epoch seconds), its `state` and this run's `spend` by kind (`workers`, `reviews`, `breakdowns`, `learn`, `prep`, `diagnose`) with their sum `spent` and `cap_left`, what's left of `--budget-total` and `budget_cap` in USD (`null` with neither). `state` is `running`; `paused` with `why` (`usage limit`, `cap`, or `sync failed: …`) and `until` (the reset, when old spend leaves the cap's span, or the next scan; `null` when unknown); or `stopped` with `why` (`Ctrl-C`, `cap`, `usage limit`, `--max reached`, `drained`, or `crashed: …`), written on exit. It is rewritten atomically each scan and at least every `--interval`, and holds only the latest state. A crash or `kill -9` writes nothing, so a reader (`dispatch_status()` in `ergon/dispatch.py`) takes a file whose pid is gone, or whose `beat` is more than 5 intervals old, as `stopped`. With `review` set, a reviewer one tier up must pass each branch before it lands; on a fail, dispatch hands the findings back to the worker (resuming its session while the prompt cache is warm, else a fresh one) and reviews again, up to `review_rounds` times (default 2), before it blocks the task with every round's reason in Notes. A branch that conflicts with its base, because the base moved meanwhile, goes back to its worker the same way to merge the base in, up to `conflict_rounds` times (default 1), before it blocks for a hand merge. A branch whose base moved but merges cleanly is never landed untested: dispatch merges the base into it itself and runs the gates again on the merge (a red there goes back to the worker as a verify fix round), up to `remerge_rounds` passes (default 3) if the base keeps moving. A run's finished tasks that land on a common branch take those passes in line, one at a time, those that made more passes first; waiting for another uses up no pass. The line covers one run only. A worker that needs a decision ends with `QUESTION:` lines (and optional `OPTIONS:`) and `RESULT: asking`; the options are peers written `<lens>: <approach> — gives up <cost>` and shown in lens order by `ergon answer`, `ergon review`, `/review` and `/t/T-NNN`, none recommended (`ergon answer` takes a lens name; an old `[options: …]` note answers by number). Dispatch keeps its branch and worktree and parks the task `blocked` under AWAITING ANSWER. You reply with `ergon answer <ID>` (human only, like `approve`), and the next dispatch scan resumes that worker with your answer: a `--watch` run (or a run still going) picks it up without a restart, and so does a task it ran that you move back to ready (`ergon set`, a re-approve). A task nobody touches after it blocks is not rerun by the same run. A bugfix, refactor or chore follow-up a worker files is approved by inheritance and worked in the same run (not counted in `--max`, but in `--budget-total`; `follow_ups`, default 10, bounds them per run); the board, `/t/T-NNN`, `ergon show` and `ergon report` show a done task as `done, N follow-ups open` until they close.
- `ergon diagnose T-NNN [--budget USD] [--timeout MIN]` asks a read-only agent (`claude -p --agent task-diagnose`, opus) why a blocked task blocked. It runs in the task's kept worktree, so it sees the branch as the worker left it, uncommitted files included (the main checkout, reading the branch through git, if the worktree is gone). It reads the block's reason, the task's brief and Notes, the newest `blocked` history row, the tail of that run's log, and the branch's `git log` and `git diff` against its base. It replies `DIAGNOSIS: <cause>` and one `NEXT: fix` (with one TASK block, checked as a breakdown's block is), `NEXT: retry — <cause that has passed>` or `NEXT: replan — <note>`. ergon writes a `diagnosis:` line to the task's Notes and a `diagnosed` history row naming the block it read. A reply with no NEXT line, or a refused TASK block, is written as `next: none` with a warning. Then it takes the next step, and leaves a `diagnosis next:` Notes line and a `diagnosis_next` history row for it:
  - **fix**: the TASK block is filed as a task with `source:` the blocked task, and the blocked task depends on it. It is `proposed`, or `ready` by inheritance under the same rules as a worker's FOUND line (a bugfix, refactor or chore, not human tier, touches declared and none protected, within `follow_up_depth`, approvals not signed, a Done when). A feature, or a fix that touches nothing, waits at `proposed` for a human. A block whose `depends:` leads back to the blocked task isn't filed.
  - **retry**: the task goes from `blocked` back to `ready`, but only if its approval still holds (an inherited one included), verifies where approvals are signed, and its brief is the one that was approved (the digest the `approved` row recorded). When the block was a red gate, ergon first reruns that gate on a clean worktree of the base, and retries only if it is green. Otherwise the retry is refused and the task waits for a human.
  - **replan**: a proposed human-tier task is filed with the note, and the blocked task depends on it.
  - **Once only**: a task that blocks again for the same reason after a retry gets no next step at all, whatever NEXT says. Its Notes say it waits for a human.

  No step changes a task's tier, `touches:` or `accept:`. It refuses a task that isn't blocked, one parked by the usage limit or on a question, and a block already diagnosed. It writes nothing if any checkout or the worktree changed while it ran (its `git status`, HEAD, or a changed file's content).

  Dispatch runs it for you: with `diagnose = true` (the default), each scan diagnoses every blocked task whose newest block has no `diagnosed` row yet, the block a task of this run just hit or one from an earlier run, each in a `--jobs` slot (`diagnose T-NNN` in the output). It skips a usage-limit park, a question, and a block a second Ctrl-C left. A block is diagnosed once, across restarts too; a run that fails is tried again by the next dispatch, not the next scan. Its cost counts toward `--budget-total` and `budget_cap`, the call is capped at what's left of them (and at `--budget`), and a spent cap or a usage-limit pause holds it until a scan that can run it. A retry it makes relaunches the task in the same run. With it on, a worker's `RESULT: blocked` files no human task (`pending  T-NNN` in the output): the diagnosis's replan files that, informed by the cause, and a fix or retry leaves nothing to clear. A red gate on the base still files its gate fix. `--dry-run` lists each as `would run  diagnose T-NNN`. `diagnose = false` turns it off, and a worker's `RESULT: blocked` files its human task as before.

  `ergon review` lists every blocked task that isn't asking or `limited` under BLOCKED, with its newest block's diagnosis, the step filed for it, and the command that acts on it (`act:`). The step is `fix T-NNN (proposed)` (act: `ergon approve T-NNN`), `fix T-NNN (ready)` (act: `ergon dispatch`), `retried at HH:MM`, `re-plan T-NNN (proposed)`, or `waits for you (<why>)` after a repeated block, a refused retry or no NEXT (act: `ergon show`, then `ergon set <ID> status=ready` or `ergon close`). A block with no diagnosis yet says `diagnosis pending` (`diagnose = false` when that's set in `.ergon.toml`, `diagnosis failed: <why>` after a failed run), keeps the run's log path, and its act is `ergon diagnose <ID>`. The board's BLOCKED group and `/t/T-NNN` show the same lines, escaped, with the filed task linked. The full text stays in the task's Notes (`ergon show`).
- `ergon import gh#123` turns a GitHub issue into a `proposed` task (see [Importing issues](#importing-issues)). When its epic merges, ergon prints the `gh issue comment` / `gh issue close` commands for you to run after you push. It never runs them.
- `ergon journal [E-NNN ...] [--all] [--model sonnet] [--budget USD]` has claude write a short journal entry per epic: what it set out to do, what landed and how the work went (fix rounds, vetoes, red verifies, questions, blocks, time waiting on a human, cost). Entries live in `<state>/runs/journal/` and show on the epic's page. The `journal` key in `.ergon.toml` (default `true`) also writes one whenever an epic finishes (see [Web board](#web-board-ergon-serve)).
- `ergon mock [T-NNN ...] [--model sonnet] [--budget USD]` has claude draw a mock of what a proposed task will look like once built, from its brief, so you can see it before you approve. With no IDs it mocks every proposed task whose `touches:` fall in the concept map's `ui.serve` or `ui.stats` components, or in `ergon/cli.py`, and whose mock is missing or stale: a task whose newest mock still matches its brief is skipped and named as skipped (name it to mock it again). A mock is a small layout tree of `heading`, `text` (with `mono` for command output), `table`, `list`, `box` and `badge` nodes holding plain text only; it is checked against that fixed schema, and any string that looks like markup or script (`<script`, `<svg`, an `on…=` attribute, `javascript:`) is refused. A reply that doesn't hold writes nothing and the command exits non-zero. Each mock lands in `<state>/runs/mock/T-NNN-<time>.json` as `{task, hash, generated, model, cost, format, body}`; `hash` is the brief's hash, so editing the brief makes the mock stale, and the newest valid file wins. `ergon serve` only reads mocks; it never runs claude for them.
- `ergon prep [--dry-run] [--model sonnet] [--budget USD] [--budget-total USD]` runs every prep step that has something stale, in this order: `fill`, `grade`, `tag`, `quiz`, `mock`, `arch`. Fill goes first because it edits briefs, which makes the later steps stale. Each step asks only about what its own check calls stale, and a step with nothing stale makes no call. `--budget` caps each call; once `--budget-total` is spent no new step starts, and a step's calls are capped at what is left. It prints what each step wrote and the total cost, writes one `prepped` history row holding each step's cost, and exits non-zero if a step warned (the later steps still run). `--dry-run` lists, per step, what is stale, or says nothing is, and asks nothing. `prep = ["fill", "grade", "tag", "quiz", "mock", "arch"]` in `.ergon.toml` (the default) lists the steps that run: leave a step out to turn it off (`--dry-run` says it is off), and `prep = []` turns prep off. An approved brief's digest never changes: fill writes only proposed briefs (and a missing `category:`), grade and tag write fields outside the digest, and quiz, mock and arch write under `<state>/runs/`. Dispatch runs prep too: each dispatch scan, plain runs and `--watch` alike, that finds something stale submits one prep job in a `--jobs` slot (one at a time). Each of its calls is capped at `--budget` and at what's left of `--budget-total`, and its cost counts toward that cap. It doesn't run while the cap is spent, while the usage limit holds, or with `prep = []`. A run asks again about an item only once its brief changes, so a step whose reply keeps failing isn't asked every scan. `--dry-run` lists it as `would run  prep` with each step's stale items, and the run summary prints prep's cost.
- `ergon serve` is a read-only web board for a browser or a phone: open work, what waits on you, live dispatch state, and each task's runs, reviews, costs and logs (see [Web board](#web-board-ergon-serve)). Loopback only unless you `--bind` elsewhere.
- **Concept map** (optional): `concepts = "concepts.toml"` in `.ergon.toml` names a map of the project's concerns and components. `ergon tag` has claude tag each task's `concepts:` with component ids from it (nothing else is accepted, and tagging never un-approves a task). `ergon related T-NNN` and the task page then list the open tasks that share a component or a concern, the done work a task builds on, and depends it seems to be missing, which `ergon check` warns about. `ergon related` also lists the files changed by the commits on main that cite the task, and the done tasks whose commits changed the same files, with files most tasks change counting for little (tagged or not). `check` also warns about each tracked file under a directory the map's components name (`ergon/`, `hooks/`, ...) that no component covers; an `[[ignore]]` entry (`id`, `files`) in the map lists the ones that need no component. `ergon related --origins` suggests each component's `introduced_by` from the task cited by the commit that first added its files, shows the evidence and writes nothing. A suggestion needs your judgement, because a file move or package split also adds files. Paste the right ones, or write `introduced_by = "none"` to silence a wrong one; until then `check` warns about each (see [Concept map](skills/ergon/SKILL.md#concept-map-optional)).
- **Function-level touches**: a `touches:` entry can name one function as `<path>/::<fn>`, e.g. `ergon/gates.py/::guard_reason`. The `/` is there so every file-level rule (`[[protect]]`, `[[accept]]`, `[[evidence]]`, `[[two_person]]`, approval by inheritance) still matches the file; plain `path::fn` is refused by `check`, `set` and dispatch. A function counts only when the concept map's `fns` list it for a component whose `files` match the path. Tasks touching different functions of a file don't overlap.
- **Companion repos**: a separate repo checked out inside this one (say, a public product repo inside a private install). Each task that touches it gets its own worktree of that repo too. You can also refuse commits there that cite tracker IDs.

**Priority.** Open work is ordered by `(cod + 25 × unblocks) / size`: the cost of delay (`cod:`, 0-100, set by `ergon grade`), plus 25 for each open task it unblocks, divided by the tier's size (haiku 1, sonnet 3, opus 8, human 3). `next`, `dispatch` and the board all use that order. A human can pin a task to the front or back with `ergon pin`, which overrides the score. Grading never un-approves a task.

Commands for the ordering:

```bash
ergon grade [--all] [--epic E] [--per 4] [--model sonnet] [--budget USD] [--dry-run]
                        # one claude -p compares tasks in pairs and writes cod:, cod_why: and graded:.
                        # Only stale tasks (new, or brief changed) unless --all
ergon fill [ID ...] [--epic E] [--model sonnet] [--dry-run]
                        # claude (read-only tools, in this checkout) fills the blank What, Done when,
                        # touches: and tier of proposed briefs; never replaces what's written
ergon pin ID first|last|clear   # HUMAN ONLY: pin a task first or last in the order, or clear the pin
```

The prep steps (`fill`, `grade`, `tag`, `quiz`, `mock` and `arch`) are also functions a caller such as dispatch can run without the command line: each has a `due()` listing what is stale (fill's blank parts, a stale `graded:` or `tagged:` stamp, no current quiz question, a missing or stale mock of a visible proposed task, a missing or stale planned map of a proposed or open epic when `concepts` is set) and a `run(model, budget)` that asks claude only about those and returns `{ran, wrote, cost, warning}`. A failed claude call comes back as the warning instead of exiting. The commands are thin wrappers around them, with the same output and exit codes.

The guide covers the workflow, schema and rules: [`skills/ergon/SKILL.md`](skills/ergon/SKILL.md), or `ergon guide`.

The only requirements are Python 3.9+ (standard library only) and git. Dispatch also needs the `claude` CLI, and `import` needs the GitHub CLI `gh`.

## What's in the box

| Path | What |
|---|---|
| `ergon/` | the CLI package (`ergon -h`; `cli.py` is the entry point), plus the hook entry points |
| `hooks/hooks.json` | PreToolUse guard and Stop-time `check`. Both do nothing in a repo without `.ergon.toml` |
| `agents/task-{haiku,sonnet,opus}.md` | worker agents: one task, commit citing its ID, end with `RESULT: done/blocked/asking` |
| `agents/task-diagnose.md` | read-only agent behind `ergon diagnose T-NNN`: says why a blocked task blocked, then `NEXT: fix`, `retry` or `replan` |
| `skills/ergon/` | the workflow guide, as a skill |
| `skills/task-audit/` | finds stale tasks and hands the human the close/drop commands |

## Install

```bash
# 1. The plugin: hooks, agents, skills
claude plugin marketplace add ~/code/ergon        # or the git URL
claude plugin install ergon@ergon                 # user scope; hooks stay silent in repos without .ergon.toml

# 2. The CLI on your PATH (humans and agents both call `ergon`)
uv tool install -e ~/code/ergon                   # or: pipx install -e ~/code/ergon
```

Then, in a project:

```bash
ergon init            # writes .ergon.toml, tasks/items, tasks/epics and the .gitignore lines
ergon init --hooks    # optional, any time: also the git commit-msg hook (next section)
ergon new epic "Ship the thing" --why "Users can't ship without it" --when-done "A release goes out with one command"
```

`--why` and `--when-done` are optional. Each one's text goes word for word under `## Why` and `## When it's done` in the epic's brief. `ergon new task` refuses both flags.

In your own terminal, `ergon new epic "Title"` asks for each one you leave out. A question comes with up to 4 numbered suggestions, in an order that means nothing. Type a number, several to combine them (`1 3`, `2 and 4`; their texts go in together, and `2 3 - also X` adds your own words), or answer in your own words. A vague answer gets a follow-up question with suggestions built from what you said, until the why names a problem someone has today and "when it's done" names something a person could check. What you typed or picked is written word for word. Press Enter to leave a section empty, and breakdown asks for it later: while the Why or When it's done is empty, a breakdown files no tasks. Its agent asks you instead, each question with up to 4 suggestions drawn from the brief and the code (none ranked; your own words are fine). `ergon breakdown E-NNN` prints them, `ergon serve`'s epic page lists them, and the `breakdown` history row keeps them (`asked`, `questions`). `ergon board` marks such an epic `<- breakdown waiting on Why / When it's done`. Write your answers into the brief and approve it again (filling a section changes what the approval covers): `ergon dispatch` then breaks the epic down again by itself, once per answered brief (each `breakdown` row records the brief `digest` it read, so the same brief is never re-run in a loop), or run `ergon breakdown E-NNN` now. With both filled, the breakdown plans tasks that together make every "When it's done" item true. Each step is one `claude -p --model haiku` call with no tools (about 2 to 6 seconds and under a cent, stopped after 20 seconds) that sees the title and your answers. If `claude` is missing, fails or takes too long, ergon uses fixed suggestions and its own simpler check for the rest of the command. With both flags given, in an agent shell (`CLAUDECODE` or `AI_AGENT` set), or when stdin isn't a terminal, nothing is asked or read and a section with no flag stays empty.

An agent in chat asks you the same two questions before it runs `ergon new epic`: why you want it, and what you expect once it's done. Each comes with at most 4 suggestions, unordered and none marked, of which you can pick several, plus room for your own words, and a vague answer gets a follow-up until the why names a problem someone has today and "when it's done" names something you could check. The agent passes your answers with `--why` and `--when-done` as you gave them; its own reading of the work goes in Goal. A dispatched agent has no one to ask, so it files the epic with both sections empty and says so in its final report. The skill (`skills/ergon/SKILL.md`, "Before `ergon new epic`") has the rules and a worked exchange.

## Agents other than Claude Code

The PreToolUse guard (`ergon hook guard`) only runs inside Claude Code. Codex, Cursor and other agents that read `AGENTS.md` meet only the CLI's own checks. `ergon init --hooks` adds a git `commit-msg` hook. From then on, git refuses any commit whose message cites a task (`T-NNN`) that has no human `approved:` stamp: a `proposed` task, one rejected to `dropped`, one hand-edited to `ready`, an ID nobody filed, or an approved task whose epic's brief isn't approved (`proposed`, dropped, or a stamp that doesn't verify). Commits citing approved tasks of approved epics, tasks without an epic, epic IDs or nothing at all go through as before.

- **Opt-in, per clone.** Without `--hooks` nothing changes. The hook lives in `.git/hooks/`, so every worktree of that clone shares it, and it isn't committed. It does nothing in a checkout without `.ergon.toml`. To turn it off, delete `.git/hooks/commit-msg`. Ergon never overwrites a `commit-msg` hook it didn't write, and never installs one when `core.hooksPath` is set (husky and the like). It prints the line to add to that hook instead: `ergon hook commit-msg "$1" || exit 1`.
- **Merges aren't checked.** A merge only brings in commits that were checked when they were made, and an epic's merge message lists its dropped tasks too.
- **A speed bump.** `git commit --no-verify` skips it, as does deleting the hook. The hook fails open if ergon crashes. It catches an agent that drifts into working an unapproved task and cites it the way the workflow asks. It doesn't stop one that is set on getting around it, and it doesn't catch work that cites no task at all.

Why a git hook and not an MCP server exposing `next`/`show`/`set`/`new` without `approve`:

- **An MCP server only binds agents that choose to use it.** These agents still have a shell, so the CLI would be just as reachable as before. Every agent's work lands through git, so a git hook is on the one path all of it takes, whichever tool made it.
- **It costs less.** A small shell script plus under a hundred lines of the ergon package, still standard library only. An MCP server is a long-running process with a protocol to keep up with, and every agent tool needs its own setup for it.
- **It checks the outcome, not the request.** The hook doesn't care how a task got to look approved, only whether the commit cites one that is. Its weakness is the same: it only sees commits.

It deliberately doesn't run the full `ergon check`. A problem in some unrelated task file would then block every commit, humans' included. The Claude Code Stop hook keeps running `check` as before.

## Signed approvals in local mode

Without it, a local approval is `status: ready` plus `approved: <name> <date>` in a gitignored file. The guard (Claude Code only) and the CLI's agent-shell check are all that stop an agent from writing that itself. `[signing]` closes that gap the way [shared mode](#shared-task-state-for-teams) does, without a state branch:

```toml
[signing]
approvers = ".ergon/approvers"   # the default
```

- **Approving signs.** `ergon approve` (and `a` in `review -i`) signs one message, a line `<ID> sha256:<digest>` per task or epic brief it approves, with `ssh-keygen -Y sign` and the key `git config user.signingkey` names (a key file, or `key::ssh-ed25519 AAAA…` for a key held in your `ssh-agent`). The signature and the message go to `<state>/approvals/`, and the `approved:` stamp names the digest (`approved: Pavel Sinelnikov 2026-11-19 sha256:3f2a9c1e`). The digest covers the brief as in shared mode (title, tier, touches, accept, What, Done when, Options with its `Chosen:` line, and the gate-weakening fields; for an epic, its title and the Why, When it's done, Goal, Out of scope and Constraints sections, the first two only when non-empty), so editing an approved brief means approving it again. One approval is one signature, however many tasks it names.
- **Only a listed key counts.** `.ergon/approvers` is an `allowed_signers` file, one line per approver: `you@example.com namespaces="ergon" ssh-ed25519 AAAA…` (or no `namespaces=`). Ergon reads it from the trunk as committed (`refs/heads/<trunk>`), never from the working tree, so an edit counts only once you commit it to the trunk. It becomes a gate file too: dispatch refuses a branch that changes it unless the task's approved `touches:` names it. Also protect it with `[[protect]]`, `touches = [".ergon/approvers"]`, `min_tier = "human"`.
- **What verifies decides.** `next`, `check`, dispatch and the commit-msg hook count a task or an open epic as approved only if a signature from a listed key covers its current brief digest. A hand-written `status: ready` plus `approved:`, an approved brief edited since, and a signature by an unlisted key all count for nothing: `next` leaves the task out, dispatch skips it, and `check` says why. Naming such a task in `approve` approves it again, its status unchanged. Auto-approved follow-ups stay `proposed`, as in shared mode.
- **It fails closed.** No `ssh-keygen` on PATH, no approvers file on the trunk, or a signature that doesn't verify means nothing counts. `approve` refuses, and writes nothing, if your key can't sign or isn't listed.
- **Use a key that needs a touch or a confirmation**: a hardware key (`ed25519-sk`), `ssh-add -c`, or an agent that prompts. A key sitting unlocked in an `ssh-agent`, or a key file without a passphrase, lets an agent in your shell sign for you, and then the signature proves nothing. An agent can still delete files in `<state>/approvals/`, which only un-approves.
- **Limits.** Reading the approvers file and `[signing]` from the trunk keeps them out of reach of an uncommitted edit and of a dispatched branch. An agent with a shell and git can still commit its own key to the trunk, or point `trunk` in the working tree's config at a branch it made; both leave commits behind. What it can't do without you is sign with your key, which is why the key should need a touch. The `approved` history row names the file that signs each approval (`signature`).
- **Turning it on.** Existing stamps don't verify, so let running work finish, then approve your `ready` and `blocked` tasks and open epics again (`ergon approve T-001 T-002 E-001`). Without `[signing]` nothing changes. Once `[signing]` is committed to the trunk, the trunk's table is the one that counts: removing it or changing `approvers` in the working tree does nothing. Turning it off is a commit to the trunk, and makes the old stamps count again. It is for local mode: `[shared]` always signs, so the two together are an error.

## Configure: `.ergon.toml`

This file lives in the main checkout, and every path in it is relative to that checkout. Every key is optional:

```toml
trunk = "main"                     # epics branch from and merge back into this
state = "tasks"                    # <state>/items, <state>/epics, <state>/runs (dispatch logs)
worktrees = ".claude/worktrees"    # <worktrees>/E-NNN per epic, <worktrees>/T-NNN per dispatched task
map = "map"                        # cards whose "→ task T-NNN" links `check` keeps honest
log = "TODO.md"                    # the log that `source: TODO.md:<line>` cites (audit checks the line)
retired = ".ergon/audit-retired.txt" # `term | gate | note` rows: nouns that make a task stale
worker_rules = ".ergon/WORKER.md"  # inlined into every dispatched prompt; `ergon rules` prints it
verify = "make test"               # run in the task worktree before landing; non-zero exit blocks (a task's `verify:` field overrides)
verify_rounds = 2                   # a red verify goes back to the worker this many times first; 0 blocks at once
review = ["haiku", "sonnet"]       # worker tiers whose branches a reviewer one tier up must pass before landing
policies = ".ergon/policies.md"     # settled review findings, human-written in the interactive review (p); inlined into worker and reviewer prompts
review_rounds = 2                  # a review fail goes back to the worker, then review again, this many times; then the task blocks (0: at once)
conflict_rounds = 1                # a branch that conflicts with its base goes back to its worker this many times; then it blocks for a hand merge (0: at once)
                                   #   the worker merges the base in its worktree, resolves only the conflicted hunks so both sides' intent
                                   #   survives, and commits the merge; dispatch checks the tip is a merge commit with the base's tip as a
                                   #   parent, no <<<<<<< / >>>>>>> lines are left, the worktree is clean and the merge is now clean; then
                                   #   the done checks, verify and review run again. Above 0, an epic whose last task lands into a
                                   #   conflicting trunk gets one resolver too (as `ergon finish E-NNN --resolve`)
                                   #   On a conflict round the worker (and the epic resolver, and the review after) is also shown the title, What and Done when of each task that landed on the base since the fork, trimmed and capped, so the other side's intent survives the merge
overlap = 1                         # running tasks that may share a touches: path; above 1 they run side by side, relying on the merge gates (remerge_rounds). No touches:, a shared gate file or reproduction, or different bases: held whatever it is
remerge_rounds = 3                 # a finished branch whose base moved but merges cleanly: dispatch merges the base in itself
                                   #   ("Merge <base> into task/<ID> (<ID>)", no worker) and reruns the done checks, the weakening check
                                   #   and the gates on the merge, so nothing lands that no gate saw; red goes to a verify fix round
                                   #   (out of verify_rounds). A base that moved again by the time it lands takes another pass, up to
                                   #   this many; then it blocks, the base kept moving (0: a moved base blocks at once). A run's finished
                                   #   tasks landing on a common branch take their passes in line, one at a time, those with more passes
                                   #   first; waiting for another uses up no pass. `accept` does
                                   #   the same for a task held at review, and sends it back to ready on a red
review_resume_secs = 3300          # a fix round resumes the worker's session only if its last request is younger than this
review_resume_tokens = 80000       # and its context smaller than this; otherwise a fresh worker on the same branch
limit_probe = true                 # read the plan's 5-hour window around each dispatch to show each task's share of it
budget_cap = 20                    # dispatch's spend over a rolling span, from the history (a restart doesn't reset it): USD over
                                   #   the last 24 hours, "20%" = 20 points of the 5-hour window over the last 5 hours, "20%/7d" =
                                   #   20 points of the weekly window over the last 7 days (a % cap is refused on an API key)
budget_call = 2                    # USD per claude -p call under --watch when --budget isn't given
journal = true                     # when an epic finishes, claude writes its journal entry (shown on /e/E-NNN); false: only `ergon journal` does
prep = ["fill", "grade", "tag", "quiz", "mock", "arch"]  # the steps `ergon prep` runs, in order; leave one out to turn it off, [] turns prep off
diagnose = true                    # dispatch diagnoses each block in a --jobs slot (one opus call, within the caps); its
                                   #   next step replaces the human task a worker's RESULT: blocked files; false turns it off

[[companion]]                      # repeatable
name = "org/product"               # how tasks name it in touches:
path = ".product/src"              # its checkout
trunk = "main"
touches = ["org/product", ".product/src"]  # default: [name, path]
forbid_tracker_ids = true
policy = "docs/public-boundary.md" # cited to workers as the reason

[[accept]]                         # repeatable; matching tasks stop at `review` until a human runs `ergon accept`
tiers = ["opus"]                   # and/or touches = ["server/**"]; a task's own `accept: yes` also opts in

[[protect]]                        # repeatable; `check` fails an open task below min_tier that touches these
touches = ["server/auth/**", "prod-db"]  # fnmatch patterns against a task's touches:
min_tier = "opus"                  # or "human"
note = "signing keys live here"    # optional, shown in the error
```

To override a worker agent for one project, put your own `.claude/agents/task-<tier>.md` in the main checkout. Dispatch uses it instead of the plugin's.

## Shared task state for teams

By default task state is local: each person has their own queue and their own `T-001`. A team can opt in to one shared queue. Add `[shared]` to `.ergon.toml`:

```toml
[shared]
remote = "origin"            # a remote name or URL
branch = "ergon-state"       # orphan branch holding items/ and epics/
# approvers = ".ergon/approvers"
```

`<state>/` then becomes a git worktree of that branch, so every command still reads and writes the same files. Every command that changes state makes a local commit there. `ergon sync` fetches, merges and pushes. **No code is ever pushed; the state branch is the only thing ergon pushes.** The design and its reasons are in [docs/shared-state.md](docs/shared-state.md).

**Setup.**

1. One person runs `ergon sync --init`. It warns if the remote is the trunk's own remote or can be read without logging in, shows how many files it will publish and asks before pushing. Then commit `[shared]` to the trunk.
2. Everyone else pulls and runs `ergon sync --join`. It needs an `<state>/` with no task files (it refuses otherwise: move them out, join, and file them again with `ergon new`).
3. Each approver sets up SSH commit signing in their clone (git 2.34+): `git config gpg.format ssh` and `git config user.signingkey ~/.ssh/id_ed25519.pub`. Use a key that needs a touch or a confirmation (a hardware key, `ssh-add -c`, an agent that prompts). A key sitting unlocked in an `ssh-agent` lets an agent in your shell sign for you, and then the signature proves nothing.
4. Add `.ergon/approvers` to the trunk: a git `allowed_signers` file, one line per approver (`you@example.com namespaces="git" ssh-ed25519 AAAA…`). A person with two keys puts each key on its own line with the same principal (the first field); lines with the same principal count as one approver:

   ```
   you@example.com namespaces="git" ssh-ed25519 AAAA…
   you@example.com namespaces="git" ssh-ed25519 AAAB…
   ```

   Ergon reads it from the remote's trunk, never from your working tree, so a change to it has to be merged upstream first. Protect it with a rule so no task below `human` can touch it:

   ```toml
   [[protect]]
   touches = [".ergon/approvers"]
   min_tier = "human"
   ```

5. Keep the policies file on the trunk. In local mode it defaults to `<state>/policies.md`, which is yours alone. In shared mode only `items/` and `epics/` travel on the state branch, and policies are inlined into every worker's and reviewer's prompt, so they don't go on the unsigned state branch. Set `policies = ".ergon/policies.md"` (or any trunk path) and commit the file through normal code review. `ergon sync --init` and `--join` print a hint while it is unset or points into `<state>/`.

**Privacy.** Syncing publishes every brief and every Note. If the code repo is public, an `ergon-state` branch on the same remote is public too. Set `remote` to the URL of a separate private repo.

**Who syncs.** Only humans and the dispatcher. `ergon sync` refuses inside an agent shell and on a `task/` branch, and the guard blocks git writes in the state worktree. An agent's `new` or `set` is committed locally and goes out at your next sync. `approve`, `accept`, `reject` and `close` sync before and after. Run logs (`runs/`) stay local, so `stats` and `report` are per machine.

`ergon stats` also prints an `approver signals` section (from the event history, falling back to the task file's `approved:` stamp): for the tasks an approver approved, how many landed, escalated, blocked (not `outside:` blocks, Ctrl-C or budget stops), asked or came back from review, fix rounds per landed task and the tier mix, with a per-week trend (`(n<3)` marks thin weeks). By default it shows only your own record (`--approver NAME` for another, `--approvers` for all); these are signals, not verdicts.

**IDs.** A new task gets the next ID over local and last-fetched remote state. If two people filed the same ID offline, sync renumbers the one that was never published (file name, `id:`, `depends:`, `source:`) and prints each change, plus any map card or log line that names the old ID. `approve` and `start` sync an unpublished task first and refuse if its ID changed, so an ID that a commit cites never changes. An approved task whose ID collides is reported and left for you to resolve.

**Concurrent edits.** Merging is per task and per field. `status` is compare-and-set: if the remote already moved the task, the remote wins and your move is dropped with a Note. `## Notes` merge as a union of lines. Other fields and the brief merge three-way; on a real conflict the remote wins and your version is saved to `<state>/conflicts/`. Every loss is printed. Dispatch claims a task by pushing `ready → doing` before it launches a worker, so two dispatchers never run the same one. It also claims an epic's breakdown by pushing a `breakdown:` field on the epic before the agent launches, so two dispatchers never break down the same epic. A task held at `review` has its `task/<ID>` branch in one clone only, and the Note says which (`held: user@host`); only that clone can `accept` it, and only that clone can `reject` it (another clone's `reject` refuses it, and still drops any proposed tasks named with it).

**Signed approvals.** In shared mode `approve` makes an SSH-signed commit with an `Ergon-Approve: T-NNN sha256:…` trailer, and the digest covers the brief. A task counts as approved only if a commit signed by a key in `.ergon/approvers` approves its current digest. Editing an approved brief means approving it again. `dispatch`, `next` and `check` verify this; the `approved:` field is a display copy that `sync` rewrites. This stops a teammate's agent or a compromised clone from pushing `status: ready` with a made-up stamp. It doesn't stop an agent that can use your signing key, which is why the key should need a touch.

**Two-person rule.** `[[two_person]]` rules (`tiers` and/or `touches`, matched like `[[accept]]`) need signed approvals of the current brief from two different people in the approvers file before a task leaves `proposed`. One person with two keys counts once. The first approval adds a Note (`approved by Pavel (1 of 2)`) and the task stays `proposed`; `ergon review` shows who is still needed. It needs `[shared]`.

Epic branches are code and still move through your normal git flow, so `set`'s check that an epic's status changes only from its branch can only see local branches.

## Working with Obsidian

`ergon obsidian [--dry-run]` turns tagged checkbox lines in an Obsidian vault into `proposed` tasks. It reads the vault, and writes to it only with `write_back = true` (below). It needs no plugin and no Obsidian running.

```toml
[obsidian]
vault = "~/Notes"        # a path, ~ expanded, may be outside the repo; it must exist
tag = "agent"            # default
exclude = ["Archive"]    # fnmatch patterns of vault folders to skip; dot-folders (.obsidian, .trash) are always skipped
write_back = false       # default; acted on from T-156. With true, lines are still imported with hash keys, and a warning says so
```

Without the table, `ergon obsidian` says it isn't configured and does nothing.

**The line format** is the Tasks plugin's: an unticked checkbox (`- [ ]` or `* [ ]`, any indent) carrying the tag as a whole tag, such as `- [ ] Compare the health plans #agent 📅 2026-12-01`. Ticked lines, untagged lines and `#agents` don't match. Each new line becomes a task with `tier: human` and `source: obsidian:<note path>#<key>`. The title is the line without the checkbox, the tag, a trailing `^block-id` and the plugin's emoji fields (📅 ⏳ 🛫 ➕ ✅ 🔁 ⏫ 🔼 🔽 and their values), cut to 70 characters. What quotes the line and names the note, and the 📅 and ⏳ dates go into Notes as `due:` and `scheduled:` lines. Vault text is untrusted, like an issue body: a task is never approved by import, and you rewrite it as a brief before approving. The command prints how many lines it found, filed and skipped as already imported. `--dry-run` prints what it would file and files nothing.

**The key** is `sha256(note path + line text)[:10]`. Editing an imported line's text (or moving it to another note) changes the key, so the link to its task is lost while `write_back` is off, and the edited line imports again as a new task. Edit the task in ergon instead, or leave the line alone.

**Write-back** is off by default; set `write_back = true` in `[obsidian]` to turn it on. Each write changes one line and keeps every other byte of the note (CRLF endings included), goes through a temp file and a rename, and is skipped and reported if the note changed between ergon reading it and writing it.

- *Block ids.* An imported line gets ` ^ergon-<hash>` appended, and `source:` becomes `obsidian:<note>#^ergon-<hash>`, so the link survives edits to the line's text. A line that already ends in a block id keeps it and is keyed on it. A task imported earlier with a hash key keeps that key (ergon finds its line by note path and text).
- *Ticking.* Each `ergon obsidian` run also looks at the tasks with an `obsidian:` source. A `done` task's line gets `- [ ]` turned into `- [x]` and ` ✅ <date> (ergon T-NNN)`; a `dropped` task's line gets ` (ergon T-NNN dropped)` and keeps its box. A block id stays the last thing on the line, so the mark goes before it. A line already ticked or already carrying an `(ergon T-NNN ...)` mark is left alone, so runs repeat safely. A line ergon can't find is reported (`T-012: line gone from Health/Insurance.md`) and nothing is written for it.
- *Without write-back, and in agent shells.* With `write_back = false` nothing is looked at. With `write_back = true` inside an agent shell (`CLAUDECODE` or `AI_AGENT` set) ergon never writes the vault: intake still files proposed tasks (with hash keys), the changes it would make are printed, and a line says writes are a human's. `--dry-run` prints them too.

- *At the end of a dispatch run.* With `write_back = true`, `ergon dispatch` runs the ticking step once after its last worker ends and prints `Obsidian: ticked T-155 in Health/Insurance.md` per change (`Obsidian: couldn't find T-155's line in …` for a line it can't find). `--watch` runs it after each task that lands; `--dry-run` lists what it would tick. Intake (filing new lines) stays with `ergon obsidian`. A write-back failure only prints a warning and changes neither a task's status nor the exit code. In an agent shell it writes nothing.

**A view of the tasks in Obsidian.** Symlink `tasks/` into the vault (`ln -s /path/to/repo/tasks ~/Notes/ergon-tasks`) and query it with a Bases view: task files keep their state in YAML frontmatter, including block-style lists. `ergon obsidian` doesn't follow symlinked folders, so it never scans the linked task files.

## Importing issues

```bash
ergon import gh#123 [--epic E-001] [--tier sonnet] [--touches a,b]   # this checkout's GitHub repo
ergon import gh:acme/app#123                                          # another repo
```

This creates a `proposed` task. Its title is the issue's title, its What quotes the issue body (cut at 4,000 characters) and its `source:` is `gh#123`. Importing the same issue twice is refused. Then, as with any proposed task, you rewrite the brief, size it and approve it. When the task's epic merges, `finish` prints one `gh issue comment` and one `gh issue close` per issue its done tasks cite. You run them after you push.

The design choices:

- **It shells out to `gh` and doesn't call the API with `urllib`.** Both would keep ergon standard-library only. `gh` already holds your login, so ergon never reads or stores a token. It also knows GitHub Enterprise hosts and which repo this checkout's remote points at. Like `git` and `claude`, it's a tool on `PATH`, not a Python dependency. Without it, `import` exits with a pointer to `gh auth login`.
- **GitHub only for now.** Linear has no official CLI, so supporting it would mean handling an API key inside ergon. `linear:ABC-12` is refused with a hint to use `ergon new task … --source linear:ABC-12`.
- **Every task has a category:** `feature` (new behaviour a user would notice), `bugfix` (existing behaviour is wrong, security holes included), `refactor` (same behaviour, better code) or `chore` (docs, help text, tests, config, tooling). Set it with `ergon new --category`, `ergon import --category` or `ergon set T-NNN category=…`; a worker's FOUND line can add `CATEGORY: …`. A feature's FOUND line should add a `CRUX: <what the choice turns on>` line and 2 to 4 peer `OPTION: <lens>: <approach> — optimizes for … — gives up … — regret if …` lines, one per lens (minimal, durable, operator, risk, defer), one of them `defer`, none marked as better than the rest: dispatch files it with a lens-format `## Options` section a human picks from with `ergon choose` before approving; a malformed or missing set is filed `proposed` with no `## Options` and a Notes line naming each problem. A bugfix, refactor or chore ignores them. Empty or unknown reads as `feature`. It isn't part of the approved brief, so changing it never un-approves a task. `ergon fill` writes a blank one on any task, `ergon show`, the board, `/review` and the task page show it, and `ergon stats` counts done tasks per category.
- **The tier is not guessed.** An imported task gets `tier: human` unless you pass `--tier`, and `tier_why` says it's unsized. An issue body is text from outside the repo that anyone can write. Dispatch skips `human` tasks, so even approving a whole epic at once can't send an unread issue to a headless worker. To make it worker-ready, give it a tier with `ergon set T-NNN tier=…` or `review -i`.
- **Nothing is closed or commented on automatically.** Ergon never pushes code, so when an epic merges the fix isn't public yet. A closed issue pointing at a commit nobody can see would be wrong. Printing the commands keeps that step with whoever pushes.

## Web board: `ergon serve`

```bash
ergon serve                          # http://127.0.0.1:4300/ (or the next free port)
ergon serve ~/code/other             # serve another project's tracker (PATH, default: the cwd)
ergon serve --port 8080
ergon serve --bind 100.101.102.103   # your tailscale IP, to read it from your phone
```

With no `--port`, it takes the first free port from 4300 up (4301, 4302, ..., up to 4399) and prints the address it chose. An explicit `--port` is never moved: if it's taken, `serve` fails.

A small read-only web view of the same state, served by the standard library's `http.server` with its CSS and JS inlined in each page. It loads nothing from elsewhere. It follows the system's light or dark setting and works at phone width.

- **The board** (`/`) shows open work by status, then tier, the way `ergon` prints it. Above it are three counts: tasks awaiting approval (`proposed`), awaiting acceptance (`review`), and awaiting an answer (open `human` tasks that a blocked worker filed). Below are the epics with their progress. A live table lists every `doing` task with its elapsed time, round, spend so far (the finished workers and reviewers of this dispatch, from the history) and the tokens of its newest transcript. The page polls `/live.json` every four seconds to keep that table current.
- **The review page** (`/review`, linked from the board's PROPOSED heading) is the thing to read before `ergon approve`. It groups the proposed tasks by dependency (linked tasks together in dependency order, each group with its own command to copy, the rest under "Independent" by tier) and shows how many have every dependency done; a dependency map (inline SVG) per epic, then one for the tasks with no epic, where each box links to its task's card and a dependency in another epic is drawn too; one card per task with its tier, `tier_why`, depends, touches, What and Done when; and findings worked out from the files at request time: `file:line` citations and path-like `touches:` entries missing from the main checkout (or a line past the file's end), an empty Done when, `tier_why` or `touches:`, and dependencies on missing or dropped tasks. At the bottom is the `ergon approve …` command to copy. The page itself approves nothing.
- **Options** (`## Options` in a task) show on `/review` and `/t/T-NNN` as a numbered list with none recommended (an old `(recommended)` is not shown): a lens section shows its crux and each lens's fields in lens order, every chosen lens (a combination marks each) shows who chose it and when, and while nothing is chosen there is an `ergon choose T-NNN <lens>` command to copy per lens, one for a combination and one for `--own` (a numbered list gets `ergon choose T-NNN N` per option). Text is escaped. `/review`'s approve commands leave out tasks with options and no choice yet and list them as "choose first"; its findings flag a proposed feature with no options or no choice; the board counts them as "awaiting choice" and lists them. Nothing is sent from the page.
- **The quiz** on `/review` is multiple choice: one try per question, then the explanation and a link to the task. It's scored in the page and nothing is sent back. Since `serve` never launches claude, the questions come from `ergon quiz`. That runs one `claude -p` (sonnet by default, no tools, from an empty folder) over the proposed briefs and writes `<state>/runs/quiz/quiz-<time>.json`. Each question stores a hash of its task's brief (title, tier, `tier_why`, depends, touches, body). The page reads the newest file and hides a question once its task has been edited or is no longer `proposed`. Running `ergon quiz` again keeps the questions that are still current and only asks about tasks that have none (`--all` asks about every task again; `--per N` sets questions per task, `--model`, `--budget USD`). With no quiz file, the section tells you to run it.
- **An epic** (`/e/E-NNN`) shows its journal entry above the replay timeline, with a muted line giving when it was generated, the model and the cost. Since `serve` never launches claude, entries come from `ergon journal [E-NNN ...] [--all] [--model sonnet] [--budget USD]`: one `claude -p` per epic (no tools, from an empty folder) over its EPIC.md (Why and When it's done when non-empty, Goal, Out of scope, Constraints), its tasks, its history rows and the commits that cite its tasks. Each lands in `<state>/runs/journal/E-NNN-<time>.json` as `{generated, model, cost, epic, body}`; older ones are kept and the newest wins. With no IDs it writes the epics that have no entry yet or have history rows newer than their latest entry; `--all` rewrites every epic, and named IDs always rewrite. When an epic finishes (`ergon finish`, or its last task landing through `set`, `accept`, `close` or dispatch) its entry is written too, after the state lock is released; set `journal = false` in `.ergon.toml` to turn that off. A failing or missing `claude` prints one warning and the epic still merges. With no entry the page says `no journal entry yet: ergon journal E-NNN`. The entry's text is escaped like task text.
- **A task** (`/t/T-NNN`) shows its frontmatter and the brief, rendered. Each worker run from `history.jsonl` gets a card with its round, tier, verdict, cost, time, reason, log, tokens, top tools and permission denials (from Claude Code's transcript), plus the `cd <worktree> && claude --resume <session>` command to pick the session up. Below that come the review verdicts by round, the full journal, and links to every raw log of the task. Run logs from before the history existed still show, read from the log file itself.

It is read-only by construction:

- Only GET and HEAD are served. Every other method gets `405`. No route writes a file (transcript summaries are cached in memory, not in `runs/transcripts.json`), runs git, or launches `claude`.
- Only files directly inside `<state>/runs/` are served, by bare name. A name with a slash, a leading dot, `..` (encoded or not), or a symlink that resolves elsewhere gets `404`. Logs are sent as `text/plain` with `nosniff`, so a log full of HTML is still shown as text.
- Task text is untrusted. Every value is HTML-escaped. The brief's markdown is a small subset (headings, lists, code, bold, task links) applied after escaping, so no raw HTML, attribute or link from a task gets through. Pages carry a Content-Security-Policy that allows only that response's own inline script and style, by nonce.
- The `Host` header must be an IP address or `localhost`. That stops a DNS-rebinding web page from reading the board through your browser. It also means you open the board by IP, not by a MagicDNS or other host name.

**The bind warning.** By default it listens on `127.0.0.1` only. Any other address has to be given with `--bind`, and ergon then prints a warning: **there is no login.** Anyone who can reach that address and port can read every task brief, run log, cost and session ID. Bind a tailnet IP or another interface only you can reach. Never bind `0.0.0.0` on a network you share, and never expose the port to the internet.

## Tests

```bash
python3 tests/run_parallel.py                  # every test, one worker process per core
python3 tests/run_parallel.py -j 4             # four workers
python3 tests/run_parallel.py test_ergon.TestAccept test_serve   # only these
```

The runner needs only the standard library. It finds the same tests as `unittest discover`, runs each one in a pool of worker processes, and prints a unittest-style report. It exits 1 if any test fails or errors. Running the tests in parallel takes the suite from about 16 minutes to under 3 on a 12-core Mac. `-v` prints each test with its time.

The serial run still works, and gives the same results:

```bash
python3 -m unittest discover -s tests
```

Each test drives the real CLI against a throwaway git repo. Dispatch is tested with a fake `claude` on `PATH`, and `import` with a fake `gh`.
