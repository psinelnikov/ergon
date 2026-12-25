# Configure: `.ergon/config.toml`

Use `easy`, `medium`, `hard` or `human` for task difficulty.
Ergon accepts `haiku`, `sonnet` and `opus` as aliases for the first three tiers, respectively.
It writes the new names on the next edit and preserves existing signed approvals.
Upgrade every clone of a shared project before writing new tier names.
Project worker files can use either spelling. Within one folder, `task-easy.md` wins over `task-haiku.md`.

This file lives in the main checkout, and every path in it is relative to that checkout. Every key is optional:

```toml
trunk = "main"                     # epics branch from and merge back into this
state = ".ergon/tasks"             # <state>/items, <state>/epics, <state>/runs (dispatch logs)
worktrees = ".ergon/worktrees"     # <worktrees>/E-NNN per epic, <worktrees>/T-NNN per dispatched task
map = "map"                        # cards whose "→ task T-NNN" links `check` keeps honest
log = "TODO.md"                    # the log that `source: TODO.md:<line>` cites (audit checks the line)
retired = ".ergon/audit-retired.txt" # `term | gate | note` rows: nouns that make a task stale
worker_rules = ".ergon/WORKER.md"  # inlined into every dispatched prompt; `ergon rules` prints it
verify = "make test"               # run in the task worktree before landing; non-zero exit blocks (a task's `verify:` field overrides)
verify_rounds = 2                   # a red verify goes back to the worker this many times first; 0 blocks at once
review = ["easy", "medium"]       # worker tiers whose branches a reviewer one tier up must pass before landing
policies = ".ergon/policies.md"     # settled review findings, human-written in the interactive review (p); inlined into worker and reviewer prompts
review_rounds = 2                  # a review fail goes back to the worker, then review again, this many times; then the task blocks (0: at once)
                                   #   a fail that claims a defect carries `REPRO: <shell command>` and `EXPECT: <what it shows when the task is
                                   #   right>`; dispatch reruns the command in a scratch worktree at the branch tip (<worktrees>/<ID>-repro,
                                   #   always removed) under the gate timeout, and only a non-zero exit sends the fail to a fix round. One that
                                   #   exits 0, times out, can't run or is missing blocks the task for you, with the rerun's output in Notes
                                   #   (no round used). `REPRO: none — <rule>` (out of scope, secrets, frontmatter...) goes to a fix round as is.
                                   #   The `review` history row's `repro` field records it (cmd, exit, seconds, log, kept)
conflict_rounds = 1                # a branch that conflicts with its base goes back to its worker this many times; then it blocks for a hand merge (0: at once)
                                   #   the worker merges the base in its worktree, resolves only the conflicted hunks so both sides' intent
                                   #   survives, and commits the merge; dispatch checks the tip is a merge commit with the base's tip as a
                                   #   parent, no <<<<<<< / >>>>>>> lines are left, the worktree is clean and the merge is now clean; then
                                   #   the done checks, verify and review run again. Above 0, an epic whose last task lands into a
                                   #   conflicting trunk gets one resolver too (as `ergon finish E-NNN --resolve`)
                                   #   On a conflict round the worker (and the epic resolver, and the review after) is also shown the title, What and Done when of each task that landed on the base since the fork, trimmed and capped, so the other side's intent survives the merge
overlap = 1                         # running tasks that may share a touches: path; above 1 they run side by side, relying on the merge gates (remerge_rounds). No touches:, a shared gate file or reproduction, or different bases: held whatever it is
touches_limit = 10                 # `ergon check` and `ergon review` warn about an open task whose touches: lists more entries than this; a human may still approve it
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
codex_compact_tokens = 150000      # a Codex worker compacts its context at this many tokens; 0 keeps the Codex default
limit_probe = true                 # required for Claude's window readings
budget_cap = "20%"                 # rolling allowance of each provider window, default 20%, or "off" for no cap; a Codex worker call stops at its share
budget_call = "20%"                # legacy alias for the same rolling cap
journal = true                     # when an epic finishes, an agent writes its journal entry (shown on /e/E-NNN); false: only `ergon journal` does
prep = ["fill", "grade", "tag", "quiz", "restate", "mock", "arch", "diagram"]  # the steps `ergon prep` runs, in order; leave one out to turn it off, [] turns prep off
diagnose = true                    # dispatch diagnoses each block in a --jobs slot (one opus call, within the caps); its
                                   #   next step replaces the human task a worker's RESULT: blocked files; false turns it off
follow_ups_default = ["bugfix", "chore"]  # written as `follow_ups:` into every new feature task (category feature or empty)
                                   #   that `new task`, a breakdown, a FOUND line, `learn` or `import` files; only bugfix,
                                   #   refactor, chore; unset or [] writes nothing (`new task --no-follow-ups` skips it)

[gates]                            # static, runtime and the gate checks: see the comments in ergon/config.py
jobs = 1                           # gate commands that may run at once in this checkout, across dispatch runs; default: no limit
                                   #   a gate waits for a free slot, and its time limit starts once it has one. The task gates, the
                                   #   gates on a merge, the gate on the base and the prove and harden proofs take a slot; a REPRO doesn't.
                                   #   Each slot is an flock on <state>/runs/dispatch/gate-slots/<n>.lock, so it frees when its holder dies

[[companion]]                      # repeatable
name = "org/product"               # how tasks name it in touches:
path = ".product/src"              # its checkout
trunk = "main"
touches = ["org/product", ".product/src"]  # default: [name, path]
forbid_tracker_ids = true
policy = "docs/public-boundary.md" # cited to workers as the reason

[[accept]]                         # repeatable; matching tasks stop at `review` until a human runs `ergon accept`
tiers = ["hard"]                   # and/or touches = ["server/**"]; a task's own `accept: yes` also opts in

[[protect]]                        # repeatable; `check` fails an open task below min_tier that touches these
touches = ["server/auth/**", "prod-db"]  # fnmatch patterns against a task's touches:
min_tier = "hard"                  # or "human"
note = "signing keys live here"    # optional, shown in the error

[style]                            # turns on the writing style line of `ergon check`
max_words = 25                     # the longest sentence it lets pass; default 25
```

Init sets `worktrees = ".ergon/worktrees"` and adds the folder to `.gitignore`.

Paths start at the root of the main checkout, not at the config file.
Some settings name ergon's own files, and ergon refuses a path outside `.ergon/` for them.
They are `state`, `worktrees`, `concepts`, `worker_rules`, `policies`, `retired`, `[gates] repros`, and `approvers` in `[signing]` and `[shared]`.
`map` and `log` name the project's own documents, so they can point anywhere.
To move a project from the old layout, see [Move a project into `.ergon/`](install.md#move-a-project-into-ergon).

Put project agent overrides in `.ergon/agents/` in the main checkout.
Ergon checks that folder first, then the bundled definitions. It ignores `.claude/agents/`.
This order applies to workers, review, breakdown and diagnosis.

## Providers

- **Both providers:** list both. Ergon picks one for each call.
- **One provider:** list only that one, or leave the line out for Claude. Ergon skips a listed CLI that is missing, so a clone with one CLI needs no edit.
- **A pin:** set `cli` in a `[tiers.<tier>]` table, as in [CLI and model per tier](#cli-and-model-per-tier).

A tier is a difficulty, and ergon finds the model. Use a tier table for the effort and for pins.

A top-level `providers` line lists the CLIs that ergon may use:

```toml
providers = ["claude", "codex"]
```

Each name is `claude` or `codex`, once. Ergon refuses an empty list, a duplicate and an unknown name.
The error names the valid values.
Without the line, every call of a tier without `cli` runs on Claude, as before.
With one entry, that provider runs every such call, with the same errors as a single provider.

With two entries, a chooser picks a provider for each call. A provider is a candidate when all of these are true:

- Its CLI is on PATH and signed in. A signed-out Claude reports no usage window.
- It can enforce the protections of the call. Claude enforces all of them.
  A Codex worker needs the permission mode `auto` or `never`.
  A text-only Codex call needs macOS on arm64, a model with [zero-tool proof](dispatch.md#proven-zero-tool-models), and the CLI version that proof names.
- For a worker with an effort, the provider's model for the tier lists that effort.
- It reports both usage windows and has at least one point left in each, under the cap.
- No usage limit or outage holds it.

**Room.** The room of a provider is its smallest number of points left across the 5-hour and weekly windows.
A lower `budget_cap` lowers it. For each running call, ergon subtracts the mean points of that provider's last 10 finished calls of the same group.

Workers, fix rounds and conflict resolutions form one group. All other calls form the other group.
A window that ergon could not measure counts in no mean.
The chooser picks the candidate with the most room. On equal room, the provider with fewer running calls wins. After that, the order of the list decides.

**Busy providers.** With a percentage cap, a running call holds all remaining points of its provider, and the next call waits for it.
Such a provider is busy, not full. The one-point check counts only the points of finished calls.

An idle candidate comes before a busy one, whatever their room. If every candidate is busy, the call waits for the one with the most room.
A crashed call leaves a hold with no live process. Its provider is full until that hold expires.

**Readings.** The chooser reuses the newest recorded reading of a provider when it is under 10 minutes old and no window has reset since.
Else it reads the windows again and records them in a `window_read` history row. A Codex reading is free. A Claude reading is one small haiku call.

The chooser decides once per call. The cap reservation stays the final check before launch.

**Helper calls.** Every helper call uses the list, through the tier of its [`[helpers]`](#helper-tiers) line.
`fill` and `diagram` read the project with read-only tools. Every other helper call is text-only.
A missing or signed-out provider gives way to the other one, with no error.

`ergon prep` asks the chooser once for each step, and all calls of that step run on its pick.
After a usage limit or an outage on one provider, the later steps run on the other one.
A `prepped` history row names the model and provider of each step, and a `learned` row names both.
Older rows have no provider field. `ergon stats` and the reports still read them.
Dispatch's own checks and its worker launches do not use the chooser yet.

**Pins.** `cli` in a `[tiers.<tier>]` table pins that tier to its CLI. The chooser does not run for it.
With a `providers` line, ergon refuses `model` without `cli` in a tier table, because the model names no provider.

`[models.claude]` and `[models.codex]` still set each provider's model for a tier.
An explicit `--model` goes to the listed provider whose CLI lists that model. Ergon refuses a name that no listed CLI lists.

## CLI and model per tier

Use a worker tier table to pin a CLI or a model, or to set the effort. This example pins a model for each difficulty.

```toml
[tiers.easy]
cli = "claude"
model = "haiku"

[tiers.medium]
model = "sonnet"

[tiers.hard]
model = "opus"
```

`claude` is the default CLI. A [`providers`](#providers) line changes it. Use each difficulty once, under its name or its alias.
For example, `[tiers.easy]` and `[tiers.haiku]` conflict even if they agree. The `human` tier has no CLI.

Model names are literal. Ergon never translates them into difficulty names.
The reviewer uses the next tier above the worker, up to `hard`. Its default is that tier's Claude model.
On both CLIs it runs [read-only](dispatch.md#read-only-reviews) and runs no tests, so a Codex reviewer needs no zero-tool proof.
Run `ergon dispatch --dry-run` to see the worker and reviewer choices.

### Model families and the lookup

Each tier maps to a model family. The provider's own CLI names the newest model in it.

| Tier | Claude | Codex |
| --- | --- | --- |
| easy | `haiku` | `luna` |
| medium | `sonnet` | `terra` |
| hard | `opus` | `sol` |

A `[models.claude]` or `[models.codex]` table replaces the family for a tier.
Its value is a family or an exact model name. An exact name is used as written.

```toml
[models.codex]
hard = "astra"           # the newest astra model
medium = "gpt-6.1-terra" # this model, as written
```

Several settings can name a model. The first one that is set wins:

1. `--model`
2. `model` in a `[tiers.<tier>]` table
3. `[models.claude]` or `[models.codex]`
4. the `model:` line of a Claude agent file, such as `agents/task-hard.md`
5. the built-in family above

The bundled agent files keep their `model:` line for interactive use. Each one names its tier's built-in family.

Before a launch, ergon asks the CLI for its models and their effort levels. Neither lookup sends a user message.
Claude Code answers the `initialize` control request. Each entry names an alias, its resolved model and its effort levels.
Codex prints `codex debug models`. A family takes the highest version with visibility `list`, never a hidden entry.

Ergon keeps a lookup for at most one hour, so a standing dispatch sees a new release. A failed lookup is not kept.
A failed Codex lookup refuses the call, and the refusal names the lookup.
After a failed Claude lookup, a call without an effort launches the family alias.
Its history row names the model that Claude Code reports. A call with an effort is refused.

The launch, the history rows and the board name the exact model, such as `claude-opus-5-6`.
A text-only Codex call, such as `quiz`, never runs the lookup.
It uses the newest model of its family with [zero-tool proof](dispatch.md#proven-zero-tool-models).
With no proven model in the family, the call fails.

### Helper tiers

Each helper call runs on a tier. The tier's settings above then pick the CLI and the model.
A `[helpers]` table changes the tier of a helper:

```toml
[helpers]
arch = "hard"
restate = "medium"
```

| Helper | Default tier |
| --- | --- |
| `intent`, `restate`, `epic_questions` | `easy` |
| `fill`, `grade`, `tag`, `quiz`, `mock`, `arch`, `diagram`, `learn`, `narrow`, `seed`, `journal` | `medium` |
| `breakdown`, `diagnose` | `hard` |

A value is `easy`, `medium` or `hard`, or an old alias of one. Ergon refuses a model name, a CLI name and `human`.
It also refuses a name that is not a helper. The error names the key and the valid values.

An explicit `--model` still wins over the table.
`ergon prep` runs each step on the tier of its own line, so `prep` and a standalone `restate` agree.
Dispatch checks the provider of each helper's own tier before it starts that helper.

The breakdown and diagnose agent files keep their `model:` line while the helper keeps its default tier.
Limit probes use `easy`. The reviewer and the conflict resolver are not helpers.

### Claude Code worker effort

```toml
[tiers.hard]
cli = "claude"
effort = "high"
```

Set `effort: medium` in a task brief to override the active tier's effort.
Use `ergon set T-NNN effort=medium` while the task is proposed.
If both settings are absent, Claude Code uses its own configuration and defaults.
`ergon fill` treats a proposed AI task with no `effort:` as a gap, even when its tier is complete.
It asks for a higher level when the task is complex or uncertain.
Fill writes the level only if the final tier's worker model supports it. The final tier includes a `[[protect]]` raise.
Fill never changes an explicit `effort:`, an approved task or a human task.
An unsupported or unknown level stays a gap, and a tier default still applies when the task has no `effort:`.
Reviewers and helpers use their usual settings. A signed approval covers `effort:` when set.
Upgrade every clone of a shared project before writing new tier names or `effort:`.

The effort levels come from the CLI's lookup. Ergon keeps no table of models or levels.
It refuses a level that the listed model does not support, and the message names the levels from the CLI.
`ergon fill` offers the same levels.

With an effort, ergon launches the exact model that the lookup lists, such as `claude-opus-5-6` for `opus`.
A settings probe before each launch checks the applied model and effort on Anthropic's first-party provider.
Clear a conflicting `CLAUDE_CODE_EFFORT_LEVEL` or set it to the selected level.
The probe refuses conflicting Claude Code settings, including a lower effort cap.

Explicit effort needs Claude Code 2.1.352 or any later version. A new release needs no update in ergon.

See the [Codex worker effort example](dispatch.md#codex-worker-effort) for Codex levels.

## The writing style check

With a `[style]` table, `ergon check` prints one line that counts three kinds of flag:

- a sentence longer than `max_words`;
- a paragraph or list item with more than six sentences;
- a parenthesis inside another parenthesis.

The line also counts the files that have a flag. Without the table, `ergon check` prints nothing about style.

`ergon check --style` prints each flag with its file, line and kind, then the counts. It needs no table, so you can try it before you turn the line on. A flag is a warning. It never makes `ergon check` fail.

The check reads these files:

- every Markdown file that git tracks;
- every Python file that git tracks, except files under `tests/`;
- every task and epic file that is not `done` or `dropped`, even when git ignores it.

In Python it reads comments, docstrings and strings of four or more words. It skips raw strings. In all files it skips front matter, fenced code, tables and URLs. An inline code span counts as one word, and so does an f-string placeholder.

The check does not read commit messages, and it does not look at dashes.
