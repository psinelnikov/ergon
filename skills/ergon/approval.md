# The one rule in full

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

`SKILL.md` gives the rule in short; this is every case and mechanism behind it.

## The one rule: humans approve, agents execute

- Every task an agent creates starts `status: proposed`. That includes tasks from breaking down an
  epic.
- **Epics are gated the same way.** Agents may propose epics: `ergon new epic` writes `status:
  proposed`. Only a human's `ergon approve E-NNN` approves the brief (Why / When it's done / Goal /
  Out of scope / Constraints), stamps `approved:` and opens the epic. Until then `next`, `start`,
  `set … status=doing` and dispatch leave its tasks alone, even approved ones. Once it's open,
  `ergon approve E-NNN` approves its proposed tasks, as before. To turn a brief down instead, a
  human runs `ergon reject E-NNN --reason R` on the proposed epic: it becomes `dropped`, the reason
  kept in its file and a `rejected` history row (in shared mode a signed state commit with an
  `Ergon-Reject: E-NNN` trailer), and its tasks are never offered or started. Like approving, that
  acts on the brief alone and says so: the epic's proposed tasks stay proposed until the human names
  the dropped epic again, which drops them. On an epic that isn't proposed, `ergon reject E-NNN`
  drops its proposed tasks, as before. In shared mode the epic's approval is signed over its brief's
  digest like a task's, so editing an approved Goal, Why or When it's done un-approves the epic: its
  tasks stop being offered, `check` fails, and a human approves it again. Epics from before this
  rule (open or done with no `approved:`) count as approved in local mode without `[signing]` only.
  In shared mode, and with `[signing]`, an open epic counts only if its signed approval verifies,
  stamp or no stamp, so an old unstamped one (or one a clone without the guard pushed) holds its
  tasks back and fails `check` until a human runs `ergon approve E-NNN` on it, which approves its
  brief again. `set` won't move an epic into or out of `proposed`, and the guard refuses agent edits
  of an epic file's `status:` or `approved:`, and a new `EPIC.md` that isn't `proposed`.
- Only a human moves a task to `ready`: either `ergon approve <ID|E-ID>` from their own terminal (it
  refuses inside agent shells and asks for confirmation), or by hand-editing `status: ready` +
  `approved: <name> <date>` (which counts for nothing in shared mode or with `[signing]`, where only
  a signed approval does).
  **Ratifying a finished task (T-452).** `ergon approve <ID>` on a `done` or `dropped` task whose
  `approved:` stamp has no `approved` history row (stamped by hand, as `check` reports) lists it
  marked `(ratify: …)` and asks at the same prompt; on `y` it stamps and records the approval as any
  approval does (signed in shared mode or with `[signing]`), the row carrying `ratified: true`, and
  the task's status stays. A decline writes nothing, an agent shell is refused, and a finished task
  that already has an `approved` row, has no stamp, has an `auto` stamp or falls under a
  `[[two_person]]` rule is left out with a line saying why. Only a task named by its own ID is
  ratified, never one an epic ID names.
- **One exception: follow-ups that aren't features.** A FOUND line from a dispatched worker
  (Dispatch below) is approved by inheritance from the task that found it, and dispatch files it
  straight to `ready`, only if all six of these hold when it is filed:
  1. its `category:` is `bugfix`, `refactor` or `chore` (empty or unknown counts as `feature`);
  2. its tier isn't `human`;
  3. its `touches:` is non-empty and no entry falls under a `[[protect]]` rule, whatever that rule's
     `min_tier`;
  4. its depth is at most `follow_up_depth` (`.ergon/config.toml`, default 3; `0` turns this off). Depth is
     the length of its `source:` chain of auto-approved tasks back to a human-approved root: a
     follow-up of a human-approved task is depth 1, a follow-up of that one depth 2;
  5. approvals aren't signed. In shared mode, or with `[signing]`, an approval is a signature over
     one task's brief, and a parent's signature can't vouch for a task that didn't exist when it was
     signed, so follow-ups stay `proposed` there, unless the signed brief delegates (T-486): a
     task's `follow_ups: [bugfix, chore]` is in its digest, so its approval also signs "direct
     follow-ups in these categories may inherit". Then the follow-up's category must be listed,
     the parent must be human-approved with its own approval verifying (`[[two_person]]` included),
     and the follow-up must match no `[[two_person]]` rule. `follow_ups:` on an auto-approved task
     delegates nothing (`check` flags it); a human writes the field (`set` and the guard refuse it; `follow_ups_default` in `.ergon/config.toml` presets it on new features from every filing path, and `new task --no-follow-ups` skips it),
     approving prints it with the brief, and the stamp (`…, delegated bugfix by follow_ups: of
     sha256:1a2b3c4d)`) and its history row name the category and the parent's signed digest;
  6. its `## Done when` isn't empty: a follow-up with nothing to work or review against waits for a
     human (its Notes line says `ergon fill <ID>` writes one).

  On top of these, the run that found it must have finished `done` (or held for `accept`), so a
  reviewer, where one is set, passed what it reported; a blocked, vetoed or asking run files every
  FOUND line `proposed`. A feature always waits for a human. The stamp says where the approval came
  from: `approved: auto bugfix follow-up of T-095 (root T-095, Pavel Sinelnikov 2026-11-17)`, and an
  `approved` history row records `by: auto` with `parent`, `root` and `depth`. `ergon check` holds
  an `auto` stamp to the six conditions for as long as the task is open. It also checks that the
  stamp names the task's `source:` and `category:`, and that its parent is validly approved itself
  (human, or `auto` all the way up). It reports a task that fails any of these, so a hand-written
  `auto` stamp on a feature fails `check`; dispatch skips such a task, and the commit-msg hook
  refuses a commit citing it. The hook also refuses a commit citing a task whose epic's brief isn't
  approved (`proposed`, dropped, or in shared mode open without a signed approval that verifies).
  The guard and `ergon set` refuse an agent's change to `category:` or `touches:` of an
  auto-approved task, so a follow-up can't be relabelled or widened after it was approved. To take
  such a task over, a human edits it back to `proposed` (its `status:` and `approved:`) and approves
  it, or drops it.
- **`check` compares stamps against history (local mode without `[signing]`, T-425).** A tripwire,
  not proof: an agent with a shell can append a row as easily as write a stamp, and signing is the
  real fix. For a task past `proposed` that has a `created` row in `history.jsonl` (older tasks are
  left alone), `check` fails a human `approved:` stamp with no `approved` row, and a `done` or
  `dropped` task with no `landed`, `closed` or `status` row to that status (`auto` stamps are
  checked as before). For a `done` or `dropped` task the first message names `ergon approve <ID>`,
  which ratifies it (above).
- **Agents never write `approved:`, never set `status: ready` on a proposed task, and never work a
  task that isn't `ready`.** `ergon set` enforces this, and `ergon check` fails on any task past
  `proposed` that has no stamp. The plugin's PreToolUse hook (`ergon hook guard`) also refuses agent
  edits that change a task file's `status:`, `approved:`, `asking:` or `answered:`, or the
  `Chosen:` line under its `## Options` (adding, changing or removing it), or the `touches:` or
  `tier:` of a task past `proposed` (part of what a human approved: changing either is a re-plan, so
  a dispatched worker ends `RESULT: blocked — re-plan: <why>`; `ergon set` refuses both from an
  agent shell or a `task/` branch too), shell writes to task files, any write to `<state>/runs/`
  (`history.jsonl` and the run logs), git commands that change where the `[shared]` remote or the
  remote the trunk tracks fetches from (`git remote set-url|rename|remove`, `remote.<name>.url` /
  `pushurl`, `url.<base>.insteadOf`, by `git config`, `-c`, `--config-env` or `GIT_CONFIG_*`), or change `branch.<trunk>.remote` / `merge` (`git branch -u`, `git push -u`, `git config`, `-c` / `GIT_CONFIG_*`),
  `approve`/`reject`/`close`/`accept`/`answer`/`choose`/`review -i`, and touching
  `CLAUDECODE`/`AI_AGENT`.
  Its Stop hook runs `check` once before a session ends. All of it is a speed bump, not security,
  and it fails open: if the guard crashes, or its process is killed or exits with any status but 0
  or 2, Claude Code runs the call it would have refused (T-548). The guard dispatch gives a worker
  fails closed instead (`worker.fail_closed`, T-521). Bypassing it breaks this rule.
- **An agent never edits code outside an approved task's worktree.** Code changes through a task:
  file it with `ergon new task`, wait for a human to approve it, and it is worked in its own
  worktree (dispatch makes one per task, `ergon start` one per epic). In the trunk's checkout the
  guard refuses the edit even when the human asked for it directly: file the task, or ask them to
  make the change themselves. An agent's edit left in the trunk's checkout makes dispatch's merges
  there fail over local changes, so the guard refuses an agent's Edit, Write, MultiEdit or
  NotebookEdit of a file git tracks in the trunk's checkout (the main worktree), and the shell
  writes whose target it can name (a redirect, `tee`, `sed -i`, `rm`, `mv`, `cp`, `git rm`/`mv`,
  also inside `bash -c` or after a `cd`), and says to file a task instead. Task files under
  `<state>/` (through `ergon new`/`set`, and Edit of a body), `.claude/` scratch, new untracked
  files and reads stay allowed, and so does everything in a task's or epic's worktree. Like the rest
  of the guard, a speed bump: a write it can't name the target of (`python -c`, `git apply`) passes,
  and a human's own shell is never checked.
- **Humans accept output too, where the project asks for it.** A task marked for acceptance (its own
  `accept: yes`, or an `[[accept]]` rule in `.ergon/config.toml` matching its tier or `touches:`) stops at
  `status: review` when dispatch would land it: verify and any reviewer agent have passed, the
  branch and worktree are kept, nothing is merged. Only a human moves it on: `ergon accept
  <ID|E-ID>` lands it (the merge dispatch would have done, then the epic closes if that was its last
  task), and `ergon reject <ID> --reason R` sends it back to `ready` with the reason in its Notes.
  Both refuse inside agent shells and ask for confirmation, like `approve`. **Agents never move a
  task out of `review`, never take `accept:` off a task, and never run `accept`.** `set` refuses the
  move, and the guard refuses the file edits and the command.
- **Answers are a human's too.** `ergon answer <ID> "<text>"` (or `ergon answer <ID>` to pick from
  the worker's options) steers what an approved task does, so it is gated like `approve`: it refuses
  inside agent shells, asks for confirmation, and the guard refuses it from a tool call. It is never
  to be exposed over HTTP. An answer only steers: it never changes `approved:`, tier, `touches:` or
  `accept:`. A question that needs one of those is a re-plan. Edit the task yourself, or close it
  and file a new one.
- **Choices are a human's too, when there is one to make.** Every feature an agent proposes
  (category `feature`, or empty: `ergon new task`, a breakdown block, a worker's FOUND line, `ergon
  learn`) is judged by the smallest-thing rule: "Build the smallest thing that meets the real
  requirements, and make its invariants explicit so it can be hardened or replaced later." If one
  variant meets it, the feature is filed as that one approach with no `## Options` and a `single:`
  line in its frontmatter saying why no second variant meets the rule (`ergon new task … --single
  "<why>"`), and a human approves it as usual; `ergon show` and `ergon review` print that line. Only
  when two or more variants meet it and the pick is a genuine human decision does the agent give a
  crux and those variants as peer alternatives, none recommended, as the task's `## Options` section
  (`ergon new task … --crux "<what the choice turns on>" --option "<lens>: <approach> | <optimizes
  for> | <gives up> | <regret if>" --option "…"`, 2 to 4, one option per lens: minimal, durable,
  operator, risk, defer; most real choices are minimal vs durable, operator and risk rarely). In an
  agent shell `new task` refuses a feature with neither `--single` nor options, `--single` beside
  options or on a bugfix, refactor or chore, and malformed options, and names each problem. `ergon
  check` fails a `single:` with no text or beside an `## Options` section, and warns on a proposed
  feature an agent filed (`source:` a task, a breakdown or `learn`) with neither. A worker building
  a feature states the invariants its change relies on, in the code or its tests. An option's
  optional fact fields (`Size`, `Complexity`, `Uncertainty`, `Reuse`, `Example strength`, `Example
  weakness`, `Touches`, `Tier fit`, `Leaves behind`, `Undo cost`, `Upgrade path`, `Assumes`,
  `Checked`, `Precedent`, `You'll notice`, `Done when changes`) go after its fourth
  part as `| <Label>: <text>` parts, in any order and any left out, e.g. `--option "minimal: … | … |
  … | … | Assumes: one worker | Touches: ergon/serve.py"`; the crux's `Settled by:` goes the same
  way, `--crux "<what the choice turns on> | Settled by: <fact>"`. A bugfix, refactor or chore needs
  none, and outside an agent shell plain `--option "<approach>"` text writes an unmarked numbered
  list. A human picks exactly one option: a lens
  option by name (`ergon choose T-NNN operator` writes `Chosen: operator by <name> <date>`), a
  numbered one by number (`ergon choose T-NNN <N>`). `ergon choose T-NNN` alone offers the options
  and takes one lens or number, as `c` in `review -i` does. When no option fits, the human asks the
  agent to rewrite the options, then chooses. It refuses an unknown or repeated lens, a
  lens on a numbered list and a number on lens options. It is gated like `approve`: it refuses
  inside agent shells, prints the options and asks for confirmation, and the guard refuses it from a
  tool call. It works on a `proposed` task with an `## Options` section only. It writes (or
  replaces) `Chosen: <lens> by <name> <date>` or `Chosen: <N> by <name> <date>` as the section's
  first line and records a `chosen` history
  row (`option`, `text`, and for a lens choice `options`, a list of that one lens). A confirmed choice
  also approves the task, as `ergon approve` would (in `review -i`, `c` writes the choice and `a`
  approves). `ergon approve` and `review -i`'s approve refuse a task whose `## Options` has no
  `Chosen:` line and name `ergon choose`; a task with no `## Options` section is approved as before.
  `ergon check` fails a task past `proposed` whose options have no choice (so a hand-written
  `status: ready` can't skip it), and a malformed section: fewer than 2 numbered items, a
  lens-format section that breaks its rules (see the task file format), or a `Chosen:` line that
  doesn't read, names a number not in the list, or names a lens the section lacks (or one twice).
  The section, choice included, is in the brief digest, so in shared mode the signed approval covers
  the choice. A choice steers only: it never changes `tier`, `touches:` or `accept:`. If the chosen
  option needs a different tier or touches, the human edits those before the choice is confirmed —
  confirming approves.
- Reviewing a long queue: `ergon review -i [--epic E-00N] [--tier T]` walks it one item at a time,
  in four groups. Proposed work, each epic brief due for approval just before its tasks (a proposed
  epic, or in shared mode an open one whose stamp doesn't verify): for a brief it prints the Why,
  When it's done, Goal, Out of scope and Constraints and offers approve / reject (a proposed brief
  only: drops it as `ergon reject E-NNN` does, its tasks stay proposed) / open in `$EDITOR` / skip,
  where approving does what `ergon approve E-NNN` does for a brief (signed in shared mode; the epic
  opens and its tasks stay `proposed`); for a task, approve / reject / change tier / open in
  `$EDITOR` / skip, plus `c` to choose for a task with options (the choice alone: `a` still
  approves, and is refused until it has one); rejecting, brief or task, asks for the reason — there
  is no dropping without one. `ergon review` lists proposed tasks with options and no choice under
  AWAITING A CHOICE, each with its options, instead of with the tasks to approve. `--tier` leaves
  briefs out (they have none); `--epic` keeps that epic's brief. Tasks awaiting an answer
  (`asking`): it prints the worker's questions and offers `a` to answer, which does what `ergon
  answer` does (same confirmation, same Notes line, the task goes `ready`; it lands at once), or
  skip. Tasks held on a review veto: `p` to save the finding as a policy, or skip. Blocked tasks with
  a close suggestion: it offers close as done (`d`), close as dropped (`x`), retry (`r`) or skip. Human
  only, like `approve`.
- Pick work with `ergon next --tier <your tier>`. Take only tasks at your tier or below. To run many
  at once, see Dispatch below.

## Signed inheritance decisions

For signed approvals, an agent call classifies the intent relation of a follow-up.
Deviation, expansion and weakening never inherit approval.
The `follow_ups:` mandate covers completion, correction, containment, preservation, hardening and maintenance.
A signed bugfix, refactor or chore covers its own correction and containment.
Only such a chain passes on after an auto hop. No current relation grants no approval (T-642).

`tasks.decide_inheritance` decides inheritance in this order: structure, hard exclusions, authority and intent.
Authority includes mandate and depth. Intent includes category and relation.
`needs_human` means the task waits at `proposed`. The worker's category is input to this decision.

## Priority: what goes first

`ergon/priority.py` orders the open work. For each task:

`score = (cod + 60 × unblocks) / size`

- **`cod`**: cost of delay, 0-100, from the task's `cod:` field. A missing or unparseable value
  counts as the neutral 50, and out-of-range values are clamped.
- **`unblocks`**: how many open tasks depend on this one, directly or through a chain. Done and
  dropped tasks don't count.
- **`size`**: easy 1, medium 3, hard 8, human 3.

Order: by score, highest first. Ties go to the cheaper tier, then the lower ID. `ergon next`,
`dispatch` and the `ergon serve` board all use this order. `ergon show` prints the score and its
parts.

A human can set the start order with the `order:` field. The full order is: tasks with a place,
then the score order, then tasks set to last. Tasks set to last go by score among themselves.

- `ergon order T-003 T-001` puts the named tasks at the front, in that order. They go ahead of every
  task ordered before.
- `ergon order --last T-003` puts the task after all the others.
- `ergon order --clear T-003` removes its place, so the score decides again.
- `ergon approve T-003 T-001 T-004` with two or more task IDs also sets the order. The batch goes
  behind the tasks that already have a place, and ahead of the score. An epic ID sets no order.
  Approving one task alone leaves its `order:` as it is.

`ergon order` takes any task that is not done or dropped, and refuses the whole command if one ID is
unknown, done or dropped. It sets when tasks start, not when they land. A dependency still wins: a
task that waits does not hold back the tasks behind it. A running dispatch uses a new order the next
time it picks a task. Ergon removes `order:` when the task becomes done or dropped.

`ergon order` needs no signature, key or confirmation, also under `[signing]` and `[shared]`:
`order:` is not in the brief digest, so a new order never un-approves a task. It is a human's choice,
so it is human only. `ergon order` refuses in an agent shell, `ergon set` refuses `order=`, and the
guard refuses an agent's edit of `order:` and `ergon order` in a tool call. `ergon show`, `ergon next`
and the priority table of `ergon serve` show the place. Each task a human orders or clears gets an
`ordered` history row.

`ergon grade [--all] [--epic E] [--per 4] [--model sonnet] [--budget PCT] [--dry-run]` sets `cod:`
by pairwise comparison (one agent call without tools). By default only stale tasks are graded: those
with no `graded:` stamp, or whose stamp no longer matches the brief. `--all` regrades every open
task. Grading writes only `cod:`, `cod_why:` and `graded:`. None of them is in the brief digest, so
grading never un-approves a task and a signed approval still holds.

## Filling in thin briefs

Every task has a `category:` (feature, bugfix, refactor or chore; `ergon new --category`, `ergon set
T-NNN category=…` while proposed). A signed approval records it (`category:<cat>` after the
digest, T-649): a relabel un-approves; a line without it grants nothing. Past proposed, `set`, the
guard and `fill` leave it. `ergon stats` counts done tasks per category.

Some fields weaken a gate: `verify:`, `prove: no`, `harden:`, `harden_layer:`, `suppress_ok:`. `ergon
set` refuses them, the guard hook refuses an agent's file edit that touches them, and a human
writes them in the file. They are in the brief digest, so writing one un-approves the task. Details:
`shared.md`, "Fields that weaken a gate".

`ergon fill [ID|E-ID ...] [--epic E] [--model sonnet] [--budget PCT] [--dry-run]` writes the parts a
proposed brief left blank: What, Done when, `touches:`, and `tier` with `tier_why:` when nobody
sized it (empty, or the placeholder a FOUND line or an import leaves). It runs one agent call per
batch of up to 8 tasks in the main checkout with Read, Grep and Glob only, so it can cite
`file:line` and name real paths. It never replaces what's written and never edits a task past
`proposed`. It backfills lens options' `Size:` (expected; a Note says why if none is honest), `Complexity:`, `Uncertainty:`, `Reuse:` only where justified. A tier below a matching `[[protect]]` minimum is raised to it. Each filled task gets a
Notes line naming what was machine-written: read it before approving. Agents may run it.


## Task file

```yaml
---
id: T-012
title: Imperative, ≤70 chars
tier: medium            # easy | medium | hard | human
category: feature       # optional: feature | bugfix | refactor | chore (empty or unknown reads as feature)
status: proposed        # proposed | ready | doing | review | blocked | done | dropped
epic: E-002             # optional
depends: [T-010]        # must be done before this is pickable
touches: [server/auth, prod-db]   # paths, hosts, nouns, companion repo names
source: TODO.md:1425    # where it came from (the `log` file, gh#123, a doc)
created: 2026-10-04
approved:               # "<name> <date>", written by a human only
tier_why: one line
single: one caller, so one helper is the only variant   # optional, a feature with no ## Options: why no second variant meets the smallest-thing rule; the filing agent writes it (never beside ## Options)
accept: yes             # optional: dispatch holds the finished branch at `review` for a human
harden: [T-050-20261101-120000]   # optional: a harden task; incident ids (stems in <state>/runs/incidents); `learn` or a human writes it
harden_layer: static    # optional, with harden: the gate the proof runs (static, the default, or runtime); `learn` or a human writes it
suppress_ok: [pkg/__init__.py]   # optional: files this task may add a suppression marker to (a re-export's `# noqa: F401`); a human writes it
verify: make test       # optional: replaces the runtime gate's command for this task; a human writes it
report_only: yes  # optional: may end done, no commit
prove: no               # optional: skip the red-on-base proof (mechanical tasks); a human writes it
cod: 60                 # optional, 0-100 cost of delay: written by `ergon grade` (absent counts as 50)
cod_why: one line       # optional, why that grade: written by `ergon grade`
graded: 2026-11-17 3f9a0c1d2e4b   # optional, `ergon grade` stamp: day and brief-hash prefix; stale once the brief changes
concepts: [approval.guard]   # optional, component ids from the concept map: written by `ergon tag`
tagged: 2026-11-18 3f9a0c1d2e4b   # optional, `ergon tag` stamp: day and brief-hash prefix; stale once the brief changes
landed: 9c1e5a2f0b7d4e3c8a6f1b2d3e4f5a6b7c8d9e0f main   # written by ergon's landing only: the commit and the branch it landed on; in shared mode its dependants wait for that code (shared.md)
---
## What
## Done when
## Options
Chosen: 1 by Pavel Sinelnikov 2026-11-19
1. Keep it in memory, an LRU of 1000 entries
2. Put it in redis
## Notes
```

`## Options` is optional: an agent's feature has one only when two or more variants meet the
smallest-thing rule; else it has a `single:` frontmatter line instead. It is either a numbered list
of 2 to 4 ways to build the task (`1. <approach>`), or the lens format: one `Crux:` line saying what
the choice turns on, then one `- <lens>: <approach>` bullet per lens with indented `Optimizes for:`,
`Gives up:` and `Regret if:` lines, in lens order (`minimal`, `durable`, `operator`, `risk`,
`defer`), none recommended:

```
## Options
Crux: whether lookups must be fast now or can wait
- minimal: an in-memory LRU in each worker, sized by config
  Optimizes for: the least code and no new service
  Gives up: one cache shared across workers
  Regret if: we scale out and the hit rate collapses
- defer: build nothing now; look again past a million rows
  Optimizes for: no work today
  Gives up: faster lookups for today's users
  Regret if: the slow page drives users away first
```

Only `ergon choose` writes the `Chosen:` line above the options. A worker builds the chosen option:
the line is part of its brief. An older line naming several lenses: build what its ` — ` text says.
`Size:` is expected on every lens option (prep backfills it); the other fact fields (`Complexity:`, `Checked:` …) stay optional,
`Settled by:` and what `check` fails are in `options.md`.

Frontmatter is a small YAML subset: `key: value` lines, quoted scalars (`status: "ready"` reads as
`ready`), and lists in either style: flow (`depends: [T-010]`) or block (`depends:` then `- T-010`
lines, as Obsidian's Properties editor writes them). Ergon reads both and always writes flow lists
and bare scalars. No nested maps, no multi-line strings. `ergon check` fails a line it can't read,
naming the file and line.

The body sections stay short. Cite `file:line`. Don't restate the spec.

Human TASK blocks include a Commands section with shell commands. Dispatch and agents never run them. Only a human runs them, through approve.

**Commands on approval.** `ergon approve T-NNN` on one human task with a Commands block shows the block, then asks.
After `y`, ergon runs the block with `sh -e` in the main checkout, on the human's terminal, so nested prompts still ask.
A read-only agent then verifies the work against the brief. Only an explicit pass closes the task, through `close`.
A signed project can need two key touches, one to approve and one to close.
Ergon runs nothing for an epic ID, several IDs, `review -i`, a task that waits for dependencies or another approver, or a brief that changed since the prompt.
A nonzero exit or a failed verification writes a Note, exits nonzero and leaves the task approved and ready. After a failed command, the next approve runs the whole block again. After a block that ran to its end, it only verifies again.
