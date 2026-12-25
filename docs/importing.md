# Importing issues

## Build a tagged map from project history

Run `ergon seed` in the existing project. Read and edit the draft it writes.
Copy the draft to the map path and set `concepts` in `.ergon/config.toml` to that path.
Run `ergon check` and commit the map and configuration.

Import past issues as described below. Run `ergon tag --budget-total PCT` until no tasks are stale.
Replace `PCT` with a percentage, such as `2%`. Read `ergon stats --by component` and `ergon related T-NNN`.

Once `concepts` is set, dispatch prep also tags stale tasks, including done tasks, within its own caps.
To tag by hand first, leave `"tag"` out of `prep` in [configuration](configuration.md).

`ergon related` lists files only from commits that cite a `T-NNN` task ID.
Its `--co-change` option counts file pairs only from those commits. Older commits do not cite a task ID.

```bash
ergon import gh#123 [--epic E-001] [--tier sonnet] [--touches a,b]   # this checkout's GitHub repo
ergon import gh:acme/app#123                                          # another repo
```

This creates a `proposed` task. Its title is the issue's title, its What quotes the issue body (cut at 4,000 characters) and its `source:` is `gh#123`. Importing the same issue twice is refused. Then, as with any proposed task, you rewrite the brief, size it and approve it. When the task's epic merges, `finish` prints one `gh issue comment` and one `gh issue close` per issue its done tasks cite. You run them after you push.

The design choices:

- **It shells out to `gh` and doesn't call the API with `urllib`.** Both would keep ergon standard-library only. `gh` already holds your login, so ergon never reads or stores a token. It also knows GitHub Enterprise hosts and which repo this checkout's remote points at. Install `gh` on your PATH. Without it, `import` exits with a pointer to `gh auth login`.
- **GitHub only for now.** Linear has no official CLI, so supporting it would mean handling an API key inside ergon. `linear:ABC-12` is refused with a hint to use `ergon new task … --source linear:ABC-12`.
- **Every task has a category:** `feature` (new behaviour a user would notice), `bugfix` (existing behaviour is wrong, security holes included), `refactor` (same behaviour, better code) or `chore` (docs, help text, tests, config, tooling). Set it with `ergon new --category`, `ergon import --category` or `ergon set T-NNN category=…`; a worker's FOUND line can add `CATEGORY: …`. A feature is judged by the smallest-thing rule, "Build the smallest thing that meets the real requirements, and make its invariants explicit so it can be hardened or replaced later." If one approach meets it, its FOUND line adds `SINGLE: <why no second variant meets the rule>` and it is filed `proposed` with that `single:` line and no `## Options`, for a human to approve as usual. Only when two or more variants meet it does it add a `CRUX: <what the choice turns on>` line and 2 to 4 peer `OPTION: <lens>: <approach> — optimizes for … — gives up … — regret if …` lines, one per lens (minimal, durable, operator, risk, defer; most real choices are minimal vs durable), none marked as better than the rest: dispatch files it with a lens-format `## Options` section a human picks from with `ergon choose` before approving; a malformed set, or neither a set nor a `SINGLE:` line, is filed `proposed` with no `## Options` and a Notes line naming each problem. A bugfix, refactor or chore ignores them. Empty or unknown reads as `feature`. It isn't in the brief digest, but in a signed mode the approval signs it beside the digest, so changing it un-approves the task (exact category, T-649); in every mode, past `proposed` it is a re-plan field like `touches:` and `tier:`: `ergon set` and the guard refuse an agent's change to it. `ergon fill` writes a blank one on a proposed task only, `ergon show`, the board, `/review` and the task page show it, and `ergon stats` counts done tasks per category.
- **The tier is not guessed.** An imported task gets `tier: human` unless you pass `--tier`, and `tier_why` says it's unsized. An issue body is text from outside the repo that anyone can write. Dispatch skips `human` tasks, so even approving a whole epic at once can't send an unread issue to a headless worker. To make it worker-ready, give it a tier with `ergon set T-NNN tier=…` or `review -i`.
- **Nothing is closed or commented on automatically.** Ergon never pushes code, so when an epic merges the fix isn't public yet. A closed issue pointing at a commit nobody can see would be wrong. Printing the commands keeps that step with whoever pushes.
