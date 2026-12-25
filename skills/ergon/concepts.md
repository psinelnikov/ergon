# Concept map

Part of the ergon guide: `SKILL.md` (next to this file) says when to read it.

## Concept map (optional)

`depends:` and shared `touches:` say how tasks are linked by order and by file. A concept map links
them by what they are about. `concepts = ".ergon/concepts.toml"` in `.ergon/config.toml` names a TOML file
that lists concerns, then components. Each is an array-of-tables entry with an `id`, so the map
parses without `tomllib` (Python 3.9):

```toml
[[concern]]
id = "approval"
label = "Humans approve, agents execute"

[[component]]
id = "approval.guard"             # letters, digits, '.', '_' or '-'
concern = "approval"              # a [[concern]] id, or a list: ["approval", "shared"]
files = ["ergon/gates.py", "hooks/*.json"]   # fnmatch patterns, like [[protect]]
terms = ["guard", "heredoc"]      # words a brief about it tends to use
fns = ["guard_reason"]            # optional: the functions that implement it
uses = ["approval.stamp"]         # optional: the components it uses
introduced_by = "T-136"           # optional: the task that creates it, or "none" (see Origins below)

[[ignore]]
id = "packaging"                  # same id rules as a component
files = ["ergon/__init__.py", "ergon/__main__.py"]   # fnmatch patterns no component needs to cover
label = "Package glue"            # optional
```

A map may also declare facets, and a component may carry labels from them:

```toml
[[facet]]
id = "risk"                       # same id rules as a component
values = ["history", "security"]  # the values a label may take
label = "What a change puts at risk"   # optional

[[component]]
id = "approval.guard"
# ... the keys above, and:
labels = ["risk:security"]        # optional: facet:value strings
```

`check` fails a label whose facet isn't declared or whose value the facet doesn't list, and names
the component. A map with no `[[facet]]` and no `labels` works as before. `ergon show T-NNN` prints
a `LABELS` line for a task: the union of the labels of its tagged components, by facet.

Don't write `[component."approval.guard"]`: the fallback parser has no quoted or dotted table names,
and `check` refuses that shape on every Python. ergon's own map is `.ergon/concepts.toml` in its repo.

`uses` lists the ids of the components that one component calls or depends on. Write it by hand.
`check` fails an unknown id and a component that names itself. A cycle is allowed. `ergon related`
reads it to find the components that a change can affect.

A `uses` entry may name one function: `"model.digest::sections"`. Then `related` lists the user only
when the change can reach that function. `check` compares each function link with the Python code
and warns about a missing target, an unused link and a direct use that the links leave out. A link
that `check` can't confirm counts as a link to the whole component, so a stale map lists more users.

A task's `concepts:` lists component ids. `ergon tag [ID|E-ID ...] [--all] [--model sonnet]
[--budget PCT] [--budget-total PCT] [--dry-run]` writes it: one agent call with no tools per batch of up to 10 tasks
picks from the map's ids, and any other id in the reply is dropped. A `tagged:` stamp (day and
brief-hash prefix, like `graded:`) makes the tags stale once the brief changes or once they name a
component the map no longer has. With no IDs, `tag` retags only stale tasks (any status but dropped,
so done tasks are tagged too); `--all` retags every one, which is what to run after a big change to
the map; named IDs are always retagged. Neither field is in the brief digest, so tagging never
un-approves a task. Agents may run it. The record goes to `<state>/runs/tag/`.

To tag a large history, run `ergon tag --budget-total 10%` without IDs.
The cap applies to each rolling provider window, including usage from earlier and concurrent calls.
The smaller cap applies if you also give `--budget`. Each batch uses the existing provider cap.
The run ends normally when either window has less than one percentage point left under the cap.
It reports how many tasks are still stale. Repeat the command when the cap has room again.
Use `--dry-run` to see the tasks and planned calls. `--all` cannot be combined with `--budget-total`.

`ergon related T-NNN` (read-only) prints, for a tagged task:
- open tasks that share a component with it, then open tasks that share only a concern.
  A component with a list of concerns counts under each. The first one is its home.
- components that use what it changes, directly or through a chain of `uses`, each with its path.
  What it changes is the components its `touches:` fall in, plus its tags. A map without `uses`
  has no such list. An untagged task gets it too. Direct users get one row each. Indirect users
  share one line with a count;
- done tasks it builds on, ranked by component overlap (Jaccard), the top 5;
- the files changed by the commits on main that cite it, from one `git log --no-merges --name-only`
  per run. A `Merge T-/E-` landing subject cites nothing, and paths under the state dir are dropped
  (shared-mode state commits cite task IDs too);
- done tasks whose citing commits changed the same files, the top 5. Each shared file weighs
  log(tasks with citing commits ÷ tasks whose commits changed it), so a file nearly every task
  changes (README, SKILL.md, shared tests) counts for almost nothing; the score is the sum, ties go
  to more shared files, then ID order. Each row lists the shared files, rarest first;
- missing depends: a component it uses whose `introduced_by` task is still open (not done or
  dropped) and isn't in its `depends:` closure.

An untagged task gets the "run `ergon tag`" hint, the list of components that use what it changes,
and the two file lists. Nothing is stored or cached: each run reads git again.

`/t/T-NNN` in `ergon serve` shows the same lists, with two exceptions. It has no list of components
that use what it changes. It has no file lists, because the page doesn't run git. `ergon check` fails a map that doesn't hold (a missing file, an unknown concern, a duplicate
id, an `introduced_by` naming a missing task) and only warns on a missing depend, on tags the map
lacks, on a dropped `introduced_by`, on uncovered files and on suggested origins. Coverage: the
leading directory of every component `files` pattern that names one (`ergon/gates.py` gives
`ergon/`, `agents` gives `agents/`) is a root, and every tracked file under a root (one `git
ls-files`) must match some component's `files` or an `[[ignore]]` entry's, the way touches match
`[[protect]]`. Each one that doesn't is a `warning:` naming it; add it to a component, or to
`[[ignore]]` when it needs none. Files outside the roots aren't checked, and the check is skipped
when git can't be run, the folder isn't a repo or the map doesn't hold. Warnings never fail `check`
and the Stop hook doesn't show them. A missing depend is a lead, not a rule: add the depend if the
task really needs that work first. By default scheduling ignores the map and dispatch holds tasks
apart by shared `touches:` only; `hold_by = "component"` makes it want a shared component too
(Dispatch, "Overlap").

Origins: `ergon related --origins` (read-only, writes nothing; agents may run it) suggests an
`introduced_by` for each component that has none. For each tracked file the component's `files`
match, it takes the commit that first added it (`git log --diff-filter=A --no-merges`, renames off)
and the task IDs that commit cites. `Merge T-/E-` landing subjects cite nothing, and neither does a
file a merge added. The suggestion is what the oldest citing commit cites, and each comes with its
evidence, one `file -> commit -> tasks` line per file. A suggestion is a guess and needs a human's
judgement. The first add is often a move or a package split, not the work that built the component:
`ergon/gates.py` was first added by the package split T-023. Paste the right ones into the map.
`introduced_by = "none"` rejects a wrong one for good. `ergon check` warns about each component that
has a suggestion and neither value set, so suggestions keep showing until someone decides.

Function-level touches: an entry may name one function as `<path>/::<fn>` (e.g.
`ergon/gates.py/::guard_reason`; one entry per function). The `/` before `::` is on purpose: every
file-level rule (`[[protect]]`, `[[accept]]`, `[[evidence]]`, `[[two_person]]`, approval by
inheritance) matches a touches entry by its `/`-separated leading parts, so the entry still falls
under a rule naming `ergon/gates.py`; plain `ergon/gates.py::guard_reason` would not, so `check`
fails it and `set` and dispatch refuse it. A function counts only when the concept map lists it
(some component's `fns` has it and one of that component's `files` patterns matches the path);
otherwise the entry is refused. Two tasks touching different functions of a file don't overlap; the
same function, or a file-level touch of the file, does.

Without a `concepts` key, `tag` and `related` say so and nothing else changes.

## Draft a map

Run `ergon seed` to propose a concept map from tracked history.
Use `--model` to select a model and `--budget` to set a provider window percentage.
Use `--dry-run` to print the evidence without a model call.
The draft is a proposal for a human to edit and commit.
Copy the edited draft to the map path, set `concepts`, and run `ergon check`.
