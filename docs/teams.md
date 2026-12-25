# Shared task state for teams

By default task state is local: each person has their own queue and their own `T-001`. A team can opt in to one shared queue. Add `[shared]` to `.ergon/config.toml`:

```toml
[shared]
remote = "origin"            # a remote name or URL
branch = "ergon-state"       # orphan branch holding items/ and epics/
# approvers = ".ergon/approvers"
```

`<state>/` then becomes a git worktree of that branch, so every command still reads and writes the same files. Every command that changes state makes a local commit there. `ergon sync` fetches, merges and pushes. **No code is ever pushed; the state branch is the only thing ergon pushes.** The design and its reasons are in [docs/shared-state.md](shared-state.md).

**Setup.**

1. Remove the `[signing]` table from `.ergon/config.toml`. `ergon init` writes one by default. `[shared]` signs every approval itself, so the two tables together are an error, and every command refuses to run.
2. One person runs `ergon sync --init`. It warns if the remote is the trunk's own remote or can be read without logging in, shows how many files it will publish and asks before pushing. Then commit `[shared]` to the trunk.
3. Everyone else pulls and runs `ergon sync --join`. It needs an `<state>/` with no task files (it refuses otherwise: move them out, join, and file them again with `ergon new`).
4. Each approver sets up SSH commit signing in their clone (git 2.34+): `git config gpg.format ssh` and `git config user.signingkey ~/.ssh/id_ed25519.pub`. Use a key that needs a touch or a confirmation (a hardware key, `ssh-add -c`, an agent that prompts). A key sitting unlocked in an `ssh-agent` lets an agent in your shell sign for you, and then the signature proves nothing.
5. Add `.ergon/approvers` to the trunk: a git `allowed_signers` file, one line per approver (`you@example.com namespaces="git" ssh-ed25519 AAAA…`). Each line must allow the `git` namespace, because shared approvals are signed git commits. A line with only `namespaces="ergon"`, as local `[signing]` uses, never verifies here, so `approve` refuses it. Write `namespaces="git,ergon"` to keep one file that works in both modes, or leave out `namespaces=`. A person with two keys puts each key on its own line with the same principal (the first field); lines with the same principal count as one approver:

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

6. Approve open work again. Shared mode doesn't read the signatures in `<state>/approvals/`, so after `ergon sync --init` no local approval counts. Once your approvers line is on the remote's trunk, approve your `ready` and `blocked` tasks and open epics again: `ergon approve T-001 T-002 E-001`.
7. Keep the policies file on the trunk. In local mode it defaults to `<state>/policies.md`, which is yours alone. In shared mode only `items/` and `epics/` travel on the state branch, and policies are inlined into every worker's and reviewer's prompt, so they don't go on the unsigned state branch. Set `policies = ".ergon/policies.md"` (or any trunk path) and commit the file through normal code review. `ergon sync --init` and `--join` print a hint while it is unset or points into `<state>/`.

**Privacy.** Syncing publishes every brief and every Note. If the code repo is public, an `ergon-state` branch on the same remote is public too. Set `remote` to the URL of a separate private repo.

**Who syncs.** Only humans and the dispatcher. `ergon sync` refuses inside an agent shell and on a `task/` branch, and the guard blocks git writes in the state worktree and git commands that repoint the `[shared]` remote or the remote the trunk tracks (`git remote set-url`, `remote.<name>.url`, `url.<base>.insteadOf`) or changing `branch.<trunk>.remote` / `merge` (`git branch -u`, `git push -u`, `git config`, `-c` / `GIT_CONFIG_*`), since approvals verify against the approvers file on the trunk fetched from it. Like the rest of the guard that is a speed bump: an agent writing `.git/config` directly isn't stopped by it. An agent's `new` or `set` is committed locally and goes out at your next sync. `approve`, `choose`, `answer`, `accept`, `reject` and `close` sync before and after. `ergon review -i` syncs once before the queue and once at the end, also when you quit early. A failed sync keeps the decision and tells you to run `ergon sync`. Run logs (`runs/`) stay local, so `stats` and `report` are per machine.

`ergon stats` also prints an `approver signals` section (from the event history, falling back to the task file's `approved:` stamp): for the tasks an approver approved, how many landed, escalated, blocked (not `outside:` blocks, Ctrl-C or budget stops), asked or came back from review, fix rounds per landed task and the tier mix, with a per-week trend (`(n<3)` marks thin weeks). By default it shows only your own record (`--approver NAME` for another, `--approvers` for all); these are signals, not verdicts.

**IDs.** A new task gets the next ID over local and last-fetched remote state. If two people filed the same ID offline, sync renumbers the one that was never published (file name, `id:`, `depends:`, `source:`) and prints each change, plus any map card or log line that names the old ID. `approve` and `start` sync an unpublished task first and refuse if its ID changed, so an ID that a commit cites never changes. An approved task whose ID collides is reported and left for you to resolve.

**Concurrent edits.** Merging is per task and per field. `status` is compare-and-set: if the remote already moved the task, the remote wins and your move is dropped with a Note. `## Notes` merge as a union of lines. Other fields and the brief merge three-way; on a real conflict the remote wins and your version is saved to `<state>/conflicts/`. Every loss is printed. Dispatch claims a task by pushing `ready → doing` before it launches a worker, so two dispatchers never run the same one. It also claims an epic's breakdown by pushing a `breakdown:` field on the epic before the agent launches, so two dispatchers never break down the same epic. A task held at `review` has its `task/<ID>` branch in one clone only, and the Note says which (`held: user@host`); only that clone can `accept` it, and only that clone can `reject` it (another clone's `reject` refuses it, and still drops any proposed tasks named with it).

**Dependencies wait for their code.** A task's status reaches every clone at the next sync, but its code reaches yours only when you pull it. So when dispatch or `accept` lands a task, it writes `landed: <commit> <branch>` on the task file. The record travels with the state branch.

In your clone, a done dependency with a record holds its dependants until your local branches have the code. Two branches count: the dependant's base, and the branch the dependency landed on. The code is there when one of them contains the recorded commit, or a commit that cites the dependency's ID. The second case covers a rebase or a squash; commits on the state branch never count.

In shared mode, `ergon board` starts with two lines. `last sync: 2026-12-23 14:05` is the time of the last successful sync on this clone, or `none on this clone yet`. `not published: T-012 new proposed, T-009 proposed->ready; run ergon sync` lists the tasks and epics with changes that the remote does not have yet, including hand edits that are not committed. It shows five and says how many more there are. The board uses no network. It compares with the remote state branch as last fetched, from the merge base, so a change that a teammate published does not show here.

Dispatch prints `held  T-002  waits for T-001's code, which landed on main as … : pull main` once per hold. It never fetches or merges code itself, and a fetch alone is not enough. Merge or pull the code into your local branch, and the next scan launches the task. `next`, `board`, `dispatch --dry-run`, `ergon serve` and the release of blocked tasks all agree on the hold.

A dependency with no record is judged by its status, as before. That covers human tasks, `report_only` tasks, tasks closed by hand and tasks that landed before this check. Only this repo's commit is recorded, so pull a companion repo's trunk yourself. The record is outside the brief digest, so it never un-approves a task, and only ergon's landing writes it.

**Signed approvals.** In shared mode `approve` makes an SSH-signed commit with an `Ergon-Approve: T-NNN sha256:… category:<category>` trailer (`sha256v2:…` for a v2 digest; The approval fact for a task is its brief digest plus its canonical category (T-649): `T-NNN sha256:<hex> category:<category>`, the same line in shared mode's `Ergon-Approve:` trailer and in `[signing]`'s approval message (an epic's line stays digest-only). The canonical category is what `tasks.category` reads: empty or unknown is `feature`, case and spaces don't count. An approval verifies only while both the digest and the canonical category equal what was signed, so any relabel un-approves the task (`bugfix` to `chore` as surely as `feature` to `bugfix`), and a parent's corrective mandate holds only for the category its verified signature records; `check` says `category changed after approval` when the brief is as signed and only the category moved. The category stays outside the brief digest, so the digests decisions sign (accept, reject, close, answer) are unchanged. Hard cut: an approval line without a category, the format before T-649, grants nothing (`check` says it is in the old format), with no migration or dual-format mode; decision lines beside it still verify, and an open task approved before it is re-approved by hand. `ergon approve` prints the category it signs.) The digest covers the brief: its title, tier, touches, accept, gate-weakening fields and whole body except `## Notes`. Briefs with only the sections covered before T-071 (a task's What, Done when and Options; an epic's Why, When it's done, Goal, Out of scope and Constraints) and Notes keep their old (v1) digest, so existing approvals keep verifying; a brief with any other section, or text above its first heading, needs a v2 approval. A task counts as approved only if a commit signed by a key in `.ergon/approvers` approves its current digest. Editing an approved brief means approving it again. `dispatch`, `next` and `check` verify this; the `approved:` field is a display copy that `sync` rewrites. This stops a teammate's agent or a compromised clone from pushing `status: ready` with a made-up stamp. It doesn't stop an agent that can use your signing key, which is why the key should need a touch.

**Two-person rule.** `[[two_person]]` rules (`tiers` and/or `touches`, matched like `[[accept]]`) need signed approvals of the current brief from two different people in the approvers file before a task leaves `proposed`. One person with two keys counts once. The first approval adds a Note (`approved by Pavel (1 of 2)`) and the task stays `proposed`; `ergon review` shows who is still needed. It needs `[shared]`.

A rule's optional `signers` asks for more people: `signers = 3` needs three different approvers. It is a whole number, 2 or more, and it can only raise the count. A task under several rules needs the highest `signers` among them. Upgrade ergon in every clone before you add it. An older ergon ignores `signers` and moves the task to `ready` after two approvals.

**Read from the remote trunk.** Three things that switch approval checks on are read from the trunk as last fetched from the `[shared]` remote (`refs/ergon/trunk`, which `sync` and `approve` refresh), never from your working tree: the approvers file, and `.ergon/config.toml`'s `[shared]` and `[[two_person]]` tables. The working tree's `[shared]` only names the remote for the first fetch; once the fetched trunk has a `[shared]` table, the fetched `[shared]` and `[[two_person]]` are used, and any command prints one warning when the working tree's differ. So a rule counts once it is merged upstream and synced, and deleting one locally does nothing. A clone whose `<state>/` is joined to the state branch stays in shared mode even if its working tree loses `[shared]`, and says why; leaving shared mode takes removing `[shared]` from the trunk upstream.

Epic branches are code and still move through your normal git flow, so `set`'s check that an epic's status changes only from its branch can only see local branches.
