# Web board and prep: serve, quiz, restate, mock, prep, journal

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

## Web board: `ergon serve`

`ergon serve [PATH] [--port N] [--bind 127.0.0.1]` starts a read-only web view of the tracker
(standard library only, no assets fetched). Pages: `/` the board (open work by status and tier,
epics with progress, what waits on a human, live `doing` state; `?label=facet:value` shows only the
tasks with that concept-map label, with facet values as links), `/review` (what to read before
approving: proposed epics with their Why, When it's done, Goal, Out of scope and Constraints and the
command to approve them, then one line per epic that has proposed tasks, linking to its page with
their number, then the proposed tasks with no epic, grouped by `depends:` (linked chains together
in dependency order, each group with its own approve command; unlinked tasks under "Independent"
by tier), a dependency map, a card per task with What and Done when, findings from files such as
missing `file:line` citations or touches, empty Done when / `tier_why` / touches and dead
depends, a multiple-choice quiz scored in the page, and the approve command to copy; the page
approves nothing; a proposed task of an epic shows on its epic's page, not here), `/metrics`
(stats, review, latency, trust pyramid, tokens; `?epic=&since=&until=`), `/e/E-NNN` (one epic; see below),
`/t/T-NNN` (a task's brief, history, runs and `claude --resume` commands, and with a concept map the
tasks it relates to), `/runs/NAME` (one raw file from `<state>/runs/`). It only answers GET and
HEAD, writes nothing, runs no git and launches no agent. Task text is escaped; the Host header must
be `localhost` or an IP literal.

No page shows a dollar amount. Usage shows as a share of each provider's 5-hour and weekly
limits, such as `5h 11%, 7d 2%`, with one pair per provider. The task, epic and `/metrics` pages
split it by provider and model. `/metrics` gives it per tier, and the epic timeline per task.
An older Claude row with only a dollar cost is estimated and marked `≈`. A row with neither
shows `not measured`.

Each Codex run card shows the turn time, tool calls, files changed by recorded patches and failed commands.
It shows turn tokens, peak input as a share of the context window, and the highest recorded usage limit share.
It includes the last five commands, the full final message and recorded reasoning summaries, with all text escaped.
If the session file is missing or unreadable, the card says so. If no reasoning text is recorded, it says so too.

The change picture on a `/review` card shows where a task's `touches:` fall in the concept map.
In it, an arrow goes from a component to each drawn one it `uses`. It also draws,
faded, the components that use the changed ones, directly or through others.

The architecture picture shows the epic's planned map before and after. It draws an arrow only for
an added or removed `uses` link. Each added, removed or changed component with users says
"used by N". Hover a component to see its unchanged uses.

`/t/T-NNN`, `/e/E-NNN` and `/review` draw the newest `ergon diagram` file, marked stale after
the brief changes. With no file, a proposed task or a proposed or open epic names the command.

`/e/E-NNN` shows the epic's frontmatter and brief, then a Tasks table. With proposed tasks, a
"Proposed tasks" section follows: the cards with their group headers, the Findings and the approve
commands, as `/review` shows them for tasks with no epic. A task with options and no choice shows
under "Choose first", not in the approve command. An epic with no proposed task has no such
section. A Quiz section follows. After them come the dependency map, the architecture, the flow
diagrams, the journal entry and the replay timeline. The Tasks table lists every task of the epic, done included. Each row gives the ID, title,
status, tier and depends. Open statuses come first, then done, by ID inside a status. A dropped task
is in neither the table nor the timeline. A table row has the HTML id `row-T-NNN`, and a card keeps
the plain task ID.

The Quiz section holds the current questions on the epic's proposed tasks, scored in the page as on
`/review`. With no quiz file, or no current question for the epic, it says so in one line.

Several projects: each `ergon serve` process serves one project, the one around PATH (default: the
cwd's). With no `--port` it takes the first free port from 4300 up (4301, 4302, ..., up to 4399) and
prints `ergon serve: http://127.0.0.1:4301/  (<project>, read-only; ...)`, so `ergon serve ~/code/a`
and then `ergon serve ~/code/b` just work. Ports follow the start order, so bookmarks can move: pass
`--port N` for a fixed one (a taken `--port` is an error, never moved). Every page names its project
in the title and the header.

Options: `/review`, `/e/E-NNN` and `/t/T-NNN` show a task's `## Options` as a numbered list with none
recommended (a lens section shows its crux and fields in lens order; every chosen lens is marked
with who and when), with an `ergon choose T-NNN <lens>` command per lens while nothing is chosen
(`ergon choose T-NNN N` per option on a numbered list), and none once chosen. The approve command of `/review` and of an epic page leaves out tasks with options and no choice
(listed as "choose first"), findings flag a proposed feature with no options or no choice, and the board counts
and lists "awaiting choice". Serve takes no input.

The quiz comes from `ergon quiz [--all] [--per 2] [--model sonnet] [--budget PCT]`, since serve
can't launch an agent. It runs one agent call with no tools over the proposed briefs and writes
`<state>/runs/quiz/quiz-<time>.json`. Each question carries its task ID and a hash of that task's
brief, and `/review` and `/e/E-NNN` hide it once the task changes or stops being `proposed`. A second run keeps
the questions that are still current and asks only about tasks without one. It's safe for agents to
run (it writes only that file), but it costs a sonnet call.

An agent's reading of each proposed brief comes from `ergon restate [--all] [--model haiku]
[--budget PCT]`. It runs one agent call with no tools (haiku by default) that restates each brief
in two or three plain sentences, saying what will change for a user and what won't. Each restatement
goes in `<state>/runs/restate/restate.json`, keyed by the hash of the brief it read. `ergon review`,
the interactive review, `/review` and `/e/E-NNN` show it under the brief, marked as the agent's reading, and
hide it once the brief changes. A second run restates only tasks with no current one; `ergon prep`
(and dispatch's prep job) runs it as its `restate` step. A restatement with recommendation wording
is refused with a warning, not stored. It's safe for agents to run (it writes only that file).

`ergon mock [T-NNN ...] [--model sonnet] [--budget PCT]` draws a script-free mock of each named
task's planned result into `<state>/runs/mock/`, checked against a fixed layout schema. With no IDs
it mocks the proposed tasks that change something visible (`ui.serve` or `ui.stats` in the concept
map, or `ergon/cli.py`) whose mock is missing or stale, and says which ones it skipped as current;
name a task to mock it again.

`ergon diagram [T-NNN|E-NNN ...] [--model sonnet] [--budget PCT]` draws diagrams of the behaviour a
task or epic will change into `<state>/runs/diagram/`. Each call reads the code with Read, Grep and
Glob only, and its reply must pass a fixed schema. With no IDs it draws the proposed tasks and the
proposed or open epics whose diagram is missing or stale. It's safe for agents to run (it writes
only those files), but it costs one sonnet call for each.

Prep steps as functions. `fill`, `grade`, `tag`, `quiz`, `restate`, `mock`, `arch` and `diagram`
each have a `due()` that lists what is stale for it, using the step's own check (fill: blank parts, `fill.due`;
grade: no current `graded:` stamp, `grade.due`; tag: no current `tagged:` stamp, `concepts.due`;
quiz: no current question in the newest quiz, `cli.quiz_due`; restate: a proposed task with no
restatement for its current brief, `cli.restate_due`; mock: a visible proposed task with a missing
or stale mock, `mock.due`; arch: a proposed or open epic with a missing or stale planned map, only
with `concepts`, `concepts.arch_due`; diagram: a proposed task or a proposed or open epic with a
missing or stale diagram, `diagram.due`), and a run function (`fill.run`, `grade.run`,
`concepts.run`, `cli.quiz_run`, `cli.restate_run`, `mock.run`, `concepts.arch_run`, `diagram.run`)
shaped like `learn.run`: it
takes a model and a per-call budget, asks the agent only about what is due, and returns `{ran, wrote,
cost, warning}`. A failed agent call or an unreadable reply is the warning, not an exit. The
commands wrap these functions; their output and exit codes are as before.

`ergon prep [--dry-run] [--model sonnet] [--budget PCT] [--budget-total PCT]` runs those steps in
order (fill, grade, tag, quiz, restate, mock, arch, diagram; fill first, since it edits briefs and
makes the rest stale), each only on what its `due()` calls stale; a step with nothing stale makes no call.
Each call uses the rolling provider cap. It prints what
each step wrote with its share of the 5-hour and weekly limits, then the total, and writes one
`prepped` history row with each step's cost; a
step that warns makes it exit non-zero after the rest run. `--dry-run` lists each step's stale items
(or says nothing is stale) and asks nothing. `prep = ["fill", "grade", "tag", "quiz", "restate",
"mock", "arch", "diagram"]` in `.ergon/config.toml` is the default; leave a step out to turn it off (`--dry-run` says
it is off), `prep = []` turns prep off. It never changes an approved brief's digest. Dispatch runs
prep too: each dispatch scan, plain runs and `--watch` alike, that finds something stale submits one
prep job in a `--jobs` slot (one at a time). Each call counts toward the rolling provider cap. It doesn't run while the cap is
spent, while the usage limit holds, or with `prep = []`. A run asks again about an item only once
its brief changes, so a step whose reply keeps failing isn't asked every scan. `--dry-run` lists it
as `would run  prep` with each step's stale items, and the run summary prints prep's share of the limits.

The epic journal comes from `ergon journal [E-NNN ...] [--all] [--model sonnet] [--budget PCT]`, for
the same reason. One agent call per epic (no tools, empty folder) gets the epic's Why / When it's
done (if filled) / Goal / Out of scope / Constraints, its tasks, its history rows and the commits
citing them, and writes `<state>/runs/journal/E-NNN-<time>.json` (`{generated, model, cost, epic,
body}`; the newest wins, older ones stay). No IDs: epics with no entry or newer history rows;
`--all`: every epic. `/e/E-NNN` shows the newest entry (escaped) above the timeline, or `no journal
entry yet: ergon journal E-NNN`. Finishing an epic writes its entry too, after the state lock is
released, unless `journal = false` in `.ergon/config.toml`; a failed agent call only warns.

**There is no login.** It listens on loopback by default. Any other `--bind` prints a warning:
anyone who can reach that address reads every task brief, run log, cost and session ID. Bind only an
interface you trust (a tailnet IP), never a public or shared network. Agents don't need it; it's for
humans watching dispatch.
