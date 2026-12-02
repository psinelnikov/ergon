# The `## Options` section in full

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

`## Options` is optional (an agent's feature has one only when two or more variants meet the
smallest-thing rule; else it has a `single:` frontmatter line instead). It is a numbered list of 2
to 4 ways to build the task (`1. <approach>`), which `ergon new task --option` writes unmarked (an
old `(recommended)` is never shown). Once a human picks, `ergon choose` puts `Chosen: <N> by <name>
<date>` (or `Chosen: own by <name> <date> — <text>`) above the list; on lens options it is `Chosen:
<lens> by <name> <date>`, or for a combination `Chosen: <lens> + <lens> [...] by <name> <date> —
<what the combination builds>` (the human's answer when choosing). A worker builds the chosen
option: the line is part of its brief. A line naming several lenses means build what its ` — ` text
says the combination builds. `ergon check` fails a combination with no such text (and one lens
carrying it), except on a done task. Only `ergon choose` writes the `Chosen:` line (see the one rule). `ergon show` and
`review -i` print the task file with its options section rendered, none marked recommended and every
chosen one marked.

The section may instead be in the lens format, which presents the options as peers with none
recommended. It opens with one `Crux:` line saying what the choice turns on, then one option per
lens, each a `- <lens>: <approach>` bullet with indented `Optimizes for:`, `Gives up:` and `Regret
if:` lines under it. The lenses, in order, are `minimal`, `durable`, `operator`, `risk` and `defer`:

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

An option may also carry optional fact fields, each an indented `<Label>: <text>` line under it, so
the options answer the same questions and read side by side. Leave out any that don't apply; none
counts toward the half-the-median length rule, so don't pad:

- `Size:` the change's estimated size as a count (`~120 lines`); `Complexity:`, `Uncertainty:` and
  `Reuse:` each `n/5` — how intricate it is, how much could go wrong or how sure the estimates are,
  how much of it already exists. `ergon serve` draws each as a fraction bar (a count fills its share
  of the biggest size in the section).
- `Example strength:` a concrete situation where its strength pays off; `Example weakness:` one
  where its weakness bites (e.g. "on a phone over the tailnet, the four-column table scrolls
  sideways").
- `Touches:` the files or subsystems it changes; `Tier fit:` whether it fits the task's tier or
  needs another; `Leaves behind:` the config, commands, state, migrations or dependencies it adds.
- `Undo cost:` how hard it is to back out; `Upgrade path:` what moving to another lens later costs.
- `Assumes:` what it rests on; `Checked:` how that was checked and what it showed, naming the check:
  the command in backticks or the `file:line` read (`ergon check` warns on one that names neither);
  `Precedent:` a `file:line` already doing the same.
- `You'll notice:` the visible result (a command or a screen); `Done when changes:` how the
  acceptance criteria differ.
- `Combines with: <lens>[, <lens>] — <what the pair gives>`: the lenses it pairs with, each one the
  section has.

The `Crux:` line may have an indented `Settled by:` line under it: the fact whose answer picks the
option.

```
## Options
Crux: whether lookups must be fast now or can wait
  Settled by: how many workers run a year from now
- minimal: an in-memory LRU in each worker, sized by config
  Optimizes for: the least code and no new service
  Gives up: one cache shared across workers
  Regret if: we scale out and the hit rate collapses
  Example strength: one worker serves the page in 20 ms
  Example weakness: with 4 workers, each misses the same key
  Touches: app/cache.py, config.toml
  Undo cost: delete one module
  Combines with: defer — an LRU now, a look again at a million rows
```

A section with only the three fields reads, checks and renders exactly as before, and its brief
digest doesn't change. `ergon show`, `ergon review` and `review -i` print the `Settled by:` under
the crux and each fact an option has after its three fields, always in the order listed above.

A section with a `Crux:` line or a `- <word>: …` bullet is read as lens format; any other is the
numbered list, read and checked as before. The options come back in lens order whatever order they
were written in, so an old `Chosen: <N>` counts in that order; a human now chooses by lens name
(one, or several to combine them). `ergon check` fails a lens-format section with recommendation
wording (`recommend`, `recommended`, `preferred` or `best`, as whole words in any case, in the crux,
its `Settled by:` or any option, fact fields included), an unknown or repeated lens, a missing or
empty approach or field, a fact field or `Settled by:` written with no text, a
`Size:`/`Complexity:`/`Uncertainty:`/`Reuse:` that doesn't start with its measure, a `Combines
with:` naming a lens the section has no option for, an option under half the median option's length,
a missing or empty `Crux:` (or more than one), fewer than 2 or more than 4 options, or numbered
items mixed in. `ergon show`, `ergon review`, `review -i`, `/review` and `/t/T-NNN` print the crux
and each option's fields in lens order, mark every chosen lens (a combination marks each) and none
recommended; `show` and `review -i` print the file with its `## Options` section replaced by that
rendering.
